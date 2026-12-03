#!/usr/bin/env python3
"""Build and deploy a supported repository into a request-scoped namespace.

This is deliberately plan-driven.  A Git URL tells us where code lives, but it
does not safely describe its database, Redis, ports, or health endpoint.  A
deployment profile supplies those reproducible Sandbox-only details.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import time
from pathlib import Path
from typing import Any

import yaml

from collect_baseline import kubectl_command, kubectl_environment, load_image_into_cluster
from artifact_cleanup import cleanup_request_image
from execution_plan import OVERRIDE_FIELDS, ConfigurationRequired, inside, read_yaml, render_plan, resolve_plan
from local_databases import blank_configuration
from network_isolation import external_egress_state
from repository_checks import CheckFailure, verify_repository
from pod_diagnostics import collect_pod_diagnostics, manifest_redaction_values
from execution_control import begin_cleanup, record_phase, record_resource, remaining_timeout


ROOT = Path(__file__).resolve().parents[1]
PROFILES = ROOT / "profiles"
RUNTIME_ROOT = ROOT / ".runtime"


def main() -> int:
    args = parse_args()
    request = safe_name(args.request_id or "local")
    namespace = f"codereferee-{request}"[:63].rstrip("-")
    RUNTIME_ROOT.mkdir(exist_ok=True)
    workspace = RUNTIME_ROOT / f"repository-{request}"
    if workspace.exists():
        raise RuntimeError(f"A repository workspace already exists for requestId={request}.")
    workspace.mkdir()
    namespace_may_exist = False
    image_load_attempted = False
    image = None
    stage = 'clone'
    checks = None
    pod_diagnostics = None
    group_state: dict[str, Any] = {}
    started = time.monotonic()
    configuration_input = None
    try:
        repository = workspace / "repository"
        clone(args.repository_url, args.branch, repository)
        if args.commit_sha:
            if not re.fullmatch(r'[a-f0-9]{40}', args.commit_sha):
                raise ConfigurationRequired('commitSha must be a full 40-character SHA.')
            run(['git', 'fetch', '--depth', '1', 'origin', args.commit_sha], cwd=repository)
            run(['git', 'checkout', '--detach', args.commit_sha], cwd=repository)
        stage = 'detect'
        if getattr(args, 'validation_file', None):
            from validation_configuration import apply_configuration
            if args.profile:
                raise ConfigurationRequired('Uploaded validation configuration cannot be combined with a profile.')
            configuration_input = apply_configuration(repository, args.validation_file.read_text(encoding='utf-8'))
        stage = 'patch'
        config_only = False
        patches = {}
        repository_commits = {}
        if getattr(args, 'repository_patches_file', None):
            from repository_patches import validate_repository_patches
            patches = validate_repository_patches(json.loads(args.repository_patches_file.read_text(encoding='utf-8')))
        if getattr(args, 'repository_commits_file', None):
            from repository_patches import validate_repository_commits
            repository_commits = validate_repository_commits(json.loads(args.repository_commits_file.read_text(encoding='utf-8')))
        if args.patch_file and not (patches or repository_commits):
            before = validation_config(repository)
            apply_patch(repository, args.patch_file)
            config_only = only_scaling_changed(repository, before)
        commit_sha = run(["git", "rev-parse", "HEAD"], cwd=repository).stdout.strip()
        record_resource('commits', commit_sha)
        config_path = inside(repository, '.codereferee/validation.yaml')
        if not args.profile and config_path.is_file() and read_yaml(config_path).get('version') in (2, 3):
            stage = 'detect'
            declaration = read_yaml(config_path)
            if declaration['version'] == 3:
                from multi_repository import resolve_repository_group
                plan = resolve_repository_group(repository, workspace, declaration,
                    {'url': args.repository_url, 'branch': args.branch, 'commitSha': commit_sha},
                    clone, run, group_state, repository_patches=patches, repository_commits=repository_commits,
                    primary_patch=args.patch_file if (patches or repository_commits) else None)
            else:
                if patches or repository_commits:
                    raise ConfigurationRequired('repositoryPatches requires a version 3 repository group.')
                plan = resolve_plan(repository)
            payload = deploy_service_group(repository, workspace, request, namespace, commit_sha, plan, args, group_state)
            if configuration_input:
                from validation_configuration import effective_configuration
                payload['configurationInput'] = effective_configuration(repository, configuration_input)
            payload.update(repository={'url': args.repository_url, 'branch': args.branch, 'commitSha': commit_sha},
                           workspaceCleanup=cleanup_workspace(workspace))
            print(json.dumps(payload))
            return 0
        if patches or repository_commits:
            raise ConfigurationRequired('repositoryPatches requires a version 3 group without an explicit profile.')
        stage = 'detect'
        plan = resolve_plan(repository, args.profile)
        profile_name = plan.get('profile')
        profile = load_profile(profile_name) if profile_name else plan
        stage = 'verify'
        if config_only:
            checks = skipped_checks(before)
        else:
            checks = verify_repository(repository, workspace / 'check-cache', request)
        image = f"codereferee/{request}:{commit_sha[:12]}"
        record_resource('images', image)
        dockerfile = inside(repository, profile.get('dockerfile', 'Dockerfile'))
        if profile.get('generatedDockerfile'):
            dockerfile = workspace / 'generated.Dockerfile'
            dockerfile.write_text(profile['generatedDockerfile'], encoding='utf-8')
        if not dockerfile.is_file():
            raise RuntimeError(f"Required Dockerfile was not found: {profile.get('dockerfile', 'Dockerfile')}")
        build_context = inside(repository, profile.get('buildContext', '.'))
        stage = 'build'
        run(["docker", "build", "--tag", image, '--label', f'codereferee.request-id={request}', "--file", str(dockerfile), str(build_context)])
        stage = 'prepare'
        # Loading can partially succeed on a multi-node cluster before raising.
        # Track the attempt independently from namespace creation.
        image_load_attempted = True
        load_image_into_cluster(image)
        if profile_name:
            template = ROOT / profile['manifestTemplate']
            if not template.is_file():
                raise RuntimeError(f'Deployment template was not found: {template}')
            rendered = render_template(template, namespace, image, profile)
            target = dict(profile['target'])
        else:
            rendered, target = render_plan(plan, namespace, image)
        namespace_may_exist = True
        stage = 'run'
        # 무엇을 끊고 측정했는지 남긴다. 외부를 쓰는 앱은 그 기능이 죽은 채로 도는데,
        # 그 사실이 리포트에 없으면 카오스 중의 500 을 레포 탓으로 읽게 된다.
        if isinstance(checks, dict):
            checks['network_isolation'] = external_egress_state()
        apply(rendered)
        target["namespace"] = namespace
        try:
            wait_rollout(namespace, target["deployment"], args.rollout_timeout_seconds)
        except Exception:
            # Collect while the failed Pods still exist. Failure to collect must
            # never replace the original deployment failure or prevent cleanup.
            try:
                values, unresolved = manifest_redaction_values(rendered, namespace)
                pod_diagnostics = collect_pod_diagnostics(namespace, target['deployment'], values,
                                                          include_text=not unresolved)
            except Exception:
                pod_diagnostics = {'pods': [], 'collection_errors': ['diagnostics_collection_failed']}
            blank = blank_configuration(repository, supplied=plan.get('env', {}))
            if blank and container_exited(pod_diagnostics):
                # 앱이 떴다가 죽었고, 레포가 비워 둔 설정 키가 있다. 그 키는 남의 서비스
                # 자격증명이라 우리가 띄워 줄 수도, 지어낼 수도 없다. 레포의 코드 결함으로
                # 보고하지 않고 '설정 필요'(89)로 돌린다. 안 뜬 앱은 어차피 판정할 수 없고,
                # 바뀌는 것은 사용자가 받는 설명뿐이다.
                #
                # 인과를 단정하지는 않는다. 옵션인 키도 목록에 들어오기 때문이다. 이미지
                # 풀 실패나 스케줄 실패는 container_exited 가 걸러낸다.
                raise ConfigurationRequired(
                    'The application container started and exited. The repository declares these '
                    'configuration values with a blank default, and the sandbox cannot supply them: '
                    + ', '.join(key['name'] for key in blank)
                    + '. Declare values in .codereferee/validation.yaml (service.env for deployment, '
                      'verification.env for build and test), or upload that configuration with the request.')
            raise
        # 앱의 healthPath는 보통 의존성을 쓰지 않아 먼저 Ready가 된다. 의존성 Pod를 기다리지 않으면
        # 의존성 시나리오가 'No Ready Pod'로 깨진다. 의존성 이미지와 설정은 Sandbox가 정하므로
        # 여기서의 실패는 레포 결함이 아니라 인프라 문제다.
        stage = 'dependencies'
        for dependency in deployments_in(rendered):
            if dependency != target['deployment']:
                wait_rollout(namespace, dependency, args.rollout_timeout_seconds)
        if configuration_input:
            from validation_configuration import effective_configuration
            configuration_input = effective_configuration(repository, configuration_input)
        workspace_cleanup = cleanup_workspace(workspace)
        print(json.dumps({
            "repository": {"url": args.repository_url, "branch": args.branch, "commitSha": commit_sha},
            "target": target,
            "image": image,
            "deploymentProfile": profile_name,
            'sandboxReport': checks,
            'workspaceCleanup': workspace_cleanup,
            **({'configurationInput': configuration_input} if configuration_input else {}),
            'executionPlan': {'source': plan['source'], 'dockerfile': 'generated' if profile.get('generatedDockerfile') else profile.get('dockerfile', 'Dockerfile'),
                              'warnings': plan.get('warnings', []), 'servicePort': target['servicePort']},
        }))
        return 0
    except Exception as exc:
        if configuration_input:
            try:
                from validation_configuration import effective_configuration
                configuration_input = effective_configuration(repository, configuration_input)
            except (ValueError, OSError):
                pass  # Preserve evidence that the original upload was applied, without hiding the failure.
        begin_cleanup()
        if group_state:
            stage = group_state.get('stage', stage)
            namespace_may_exist = group_state.get('namespace_may_exist', False)
            pod_diagnostics = group_state.get('pod_diagnostics')
            checks = group_state.get('checks')
        namespace_removed = not namespace_may_exist
        if namespace_may_exist:
            namespace_removed = delete_namespace(namespace)
        cleanup = {'namespace_removed': namespace_removed}
        if group_state.get('images'):
            cleanup['images'] = []
            for name, group_image in group_state['images'].items():
                try:
                    cleanup['images'].append(dict(cleanup_request_image(group_image, namespace,
                        remove_from_kind=name in group_state.get('loaded', set()) and namespace_removed), service=name))
                except (OSError, subprocess.TimeoutExpired, ValueError):
                    cleanup.setdefault('errors', []).append('Image cleanup failed for service ' + name)
        if image:
            try:
                cleanup.update(cleanup_request_image(image, namespace, remove_from_kind=image_load_attempted and namespace_removed))
            except (OSError, subprocess.TimeoutExpired):
                cleanup['errors'] = ['Artifact cleanup failed.']
        cleanup['workspace_cleanup'] = cleanup_workspace(workspace)
        message = str(exc)[-6000:]
        if isinstance(exc, CheckFailure):
            checks = exc.report
            stage = checks['failed_step']
        timed_out = isinstance(exc, subprocess.TimeoutExpired) or bool((checks or {}).get('timed_out'))
        fetch_unavailable = stage == 'clone' and any(term in message for term in (
            'Could not resolve host', 'Failed to connect to', 'Connection reset', '503 Server Error'))
        infra = fetch_unavailable or timed_out or bool((checks or {}).get('infrastructure_error')) or isinstance(exc, (FileNotFoundError, OSError)) or stage in ('prepare', 'dependencies') or any(
            term in message.lower() for term in ('cannot connect to the docker daemon', 'dockerdesktoplinuxengine', 'error during connect'))
        code = None if infra else (89 if isinstance(exc, ConfigurationRequired) else
            (checks or {}).get('exit_code', 1))
        report = dict(checks or {}, schema_version='sandbox-result.v1', outcome='failed', failed_step=stage,
            configuration_required=isinstance(exc, ConfigurationRequired))
        if isinstance(exc, ConfigurationRequired) and exc.candidates:
            report['configuration_candidates'] = exc.candidates
        if group_state.get('service'):
            report['failed_service'] = group_state['service']
            if group_state.get('service_repositories'):
                report['failed_repository'] = group_state['service_repositories'][group_state['service']]
        if group_state.get('repository'):
            report['failed_repository'] = group_state['repository']
        if group_state.get('timings'):
            report['service_timings'] = group_state['timings']
        report.setdefault('verification_declared', False)
        if timed_out:
            report['execution_limit'] = {'stage': stage,
                'elapsedSeconds': round(time.monotonic()-started, 2),
                'limitSeconds': getattr(exc, 'timeout', None) or (checks or {}).get('execution_limit_seconds'),
                'elapsedScope': 'request', 'limitScope': 'stage',
                'validationSupport': 'unsupported_within_budget'}
        if pod_diagnostics is not None:
            report['pod_diagnostics'] = pod_diagnostics
        print(json.dumps({'executionFailure': True, 'result': {
            'schemaVersion': 'sandbox-result.v1', 'observationStatus': 'infrastructure_error' if infra else 'observed',
            'infraError': ('sandbox_execution_timeout' if timed_out else 'execution_infrastructure_error') if infra else None, 'exitCode': code,
            'failureKind': 'execution_limit' if timed_out else ('infrastructure' if infra else 'repository_execution'),
            'failurePhase': stage, 'stoppedAt': stage,
            'validationSupport': 'unsupported_within_budget' if timed_out else None,
            'budget': {'stage': stage, 'elapsedSeconds': round(time.monotonic()-started, 2),
                       'limitSeconds': getattr(exc, 'timeout', None) or (checks or {}).get('execution_limit_seconds'),
                       'elapsedScope': 'request', 'limitScope': 'stage'} if timed_out else None,
            'timedOut': timed_out, 'durationMillis': round((time.monotonic()-started)*1000),
            'stdout': '', 'stderr': message, 'serverStarted': False, 'serviceCheckAttempted': stage == 'run',
            'browserCheckAttempted': False, 'requestId': args.request_id,
            'sandboxReport': report,
            'source': {'artifact_cleanup': cleanup, 'workspace_cleanup': cleanup['workspace_cleanup'],
                       **({'configuration_input': configuration_input} if configuration_input else {}),
                       **({'service_repositories': group_state['service_repositories']}
                          if group_state.get('service_repositories') else {}),
                       **({'repositories': group_state['repositories']} if group_state.get('repositories') else {}),
                       **({'repository_patches': group_state['repository_patches']}
                          if group_state.get('repository_patches') else {})}}}))
        return 1
    finally:
        if workspace.exists():
            cleanup_workspace(workspace)


def deploy_service_group(repository: Path, workspace: Path, request: str, namespace: str,
                         commit_sha: str, plan: dict, args: argparse.Namespace, state: dict) -> dict:
    from multi_service import render_services, verification_report, workload_name
    state.update(images={}, loaded=set(), timings=[], stage='verify')
    reports = {}
    def measured(stage, name, operation):
        state.update(stage=stage, service=name)
        started = time.monotonic()
        try:
            return operation()
        finally:
            state['timings'].append({'stage': stage, 'service': name,
                                     'durationSeconds': round(time.monotonic() - started, 3)})
    if plan.get('sharedVerification'):
        try:
            state['checks'] = measured('verify', None, lambda: verify_repository(repository, workspace / 'check-shared', request))
            state['checks'].update(verification_scope='repository', verification_service_group=plan['serviceOrder'])
        except CheckFailure as exc:
            state['checks'] = dict(exc.report, verification_scope='repository')
            raise
    for name in ([] if plan.get('sharedVerification') else plan['serviceOrder']):
        config = plan['services'][name]
        source_root = state.get('repository_roots', {}).get(config.get('repositoryName'), repository)
        try:
            reports[name] = measured('verify', name, lambda: verify_repository(
                inside(source_root, config['verificationDirectory']), workspace / ('check-' + name), request))
            if config.get('repositoryName'):
                reports[name]['repository'] = config['repositoryName']
        except CheckFailure as exc:
            state['checks'] = dict(exc.report, failed_service=name)
            raise
    if not plan.get('sharedVerification'):
        state['checks'] = verification_report(reports)
    return build_and_deploy_service_group(repository, workspace, request, namespace, commit_sha, plan, args, state)


def build_and_deploy_service_group(repository: Path, workspace: Path, request: str, namespace: str,
                                   commit_sha: str, plan: dict, args: argparse.Namespace, state: dict) -> dict:
    """Deployment phase after real checks; also used by local phase-by-phase diagnostics.

    The HTTP/CLI entry point always obtains state['checks'] from verify_repository.
    There is no request option for supplying or skipping verification.
    """
    from multi_service import render_services, workload_name
    if state.get('checks', {}).get('outcome') != 'passed':
        raise RuntimeError('Service deployment requires successful repository checks.')
    state.setdefault('images', {})
    state.setdefault('loaded', set())
    state.setdefault('timings', [])
    def measured(stage, name, operation):
        state.update(stage=stage, service=name)
        started = time.monotonic()
        try:
            return operation()
        finally:
            state['timings'].append({'stage':stage, 'service':name,
                                     'durationSeconds':round(time.monotonic()-started,3)})
    for name in plan['serviceOrder']:
        config = plan['services'][name]
        source_name = config.get('repositoryName')
        source_root = state.get('repository_roots', {}).get(source_name, repository)
        source_sha = plan.get('repositories', {}).get(source_name, {}).get('commitSha', commit_sha)
        image = f'codereferee/{request}/svc-{name}:{source_sha[:12]}'
        record_resource('images', image)
        state['images'][name] = image
        dockerfile = inside(source_root, config['dockerfile'])
        if config.get('generatedDockerfile'):
            dockerfile = workspace / (name + '.Dockerfile')
            dockerfile.write_text(config['generatedDockerfile'], encoding='utf-8')
        measured('build', name, lambda: run(['docker', 'build', '--tag', image,
            '--label', f'codereferee.request-id={request}', '--file', str(dockerfile),
            str(inside(source_root, config['buildContext']))]))
        state['loaded'].add(name)  # a load can partially succeed before raising
        measured('prepare', name, lambda: load_image_into_cluster(image))
    state.update(stage='prepare', service=None)
    rendered, target, targets = render_services(plan, namespace, state['images'])
    documents = list(yaml.safe_load_all(rendered))
    app_names = {workload_name(name) for name in plan['services']}
    state['namespace_may_exist'] = True
    base = [doc for doc in documents if doc['metadata']['name'] not in app_names]
    apply(yaml.safe_dump_all(base))
    state['stage'] = 'dependencies'
    for dependency in plan['dependencies']:
        measured('dependencies', None, lambda: wait_rollout(namespace, dependency, args.rollout_timeout_seconds))
    for name in plan['serviceOrder']:
        workload = workload_name(name)
        state.update(stage='prepare', service=name)
        apply(yaml.safe_dump_all([doc for doc in documents if doc['metadata']['name'] == workload]))
        try:
            measured('run', name, lambda: wait_rollout(namespace, workload, args.rollout_timeout_seconds))
        except Exception:
            try:
                values, unresolved = manifest_redaction_values(rendered, namespace)
                state['pod_diagnostics'] = dict(collect_pod_diagnostics(namespace, workload, values,
                    include_text=not unresolved), service=name)
            except Exception:
                state['pod_diagnostics'] = {'pods': [], 'service': name,
                                            'collection_errors': ['diagnostics_collection_failed']}
            raise
    return {'target': target, 'services': targets, 'images': list(state['images'].values()),
            'image': state['images'][plan['targetService']], 'deploymentProfile': None,
            'sandboxReport': dict(state['checks'], service_timings=state['timings']),
            'executionPlan': {'source': plan['source'], 'entryService': plan['entryService'],
                              'targetService': plan['targetService'], 'serviceOrder': plan['serviceOrder'],
                              **({'repositories': plan['repositories'], 'serviceRepositories': {
                                  name: config['repositoryName'] for name, config in plan['services'].items()}}
                                 if plan.get('repositories') else {}),
                              **({'repositoryPatches': plan['repositoryPatches']}
                                 if plan.get('repositoryPatches') else {}),
                              'servicePort': target['servicePort'], 'warnings': plan['warnings']}}


def cleanup_workspace(workspace: Path) -> dict:
    """Delete only the exact request scratch directory, including readonly Git files."""
    from request_recovery import cleanup_workspace as cleanup
    return cleanup(workspace, RUNTIME_ROOT)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Deploy a supported repository for a Chaos run.")
    parser.add_argument("--repository-url", required=True)
    parser.add_argument("--branch")
    parser.add_argument('--commit-sha')
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--profile", help="Optional checked-in Sandbox deployment profile override.")
    parser.add_argument("--patch-file", type=Path)
    parser.add_argument('--validation-file', type=Path, help='Request-scoped validation YAML; applied before refinement patches.')
    parser.add_argument('--repository-patches-file', type=Path)
    parser.add_argument('--repository-commits-file', type=Path)
    parser.add_argument("--rollout-timeout-seconds", type=int, default=240)
    return parser.parse_args()


def load_profile(name: str) -> dict[str, Any]:
    if not re.fullmatch(r"[a-z0-9-]+", name):
        raise RuntimeError("Invalid deployment profile name.")
    path = PROFILES / f"{name}.json"
    if not path.is_file():
        raise RuntimeError(f"Unsupported deployment profile: {name}")
    profile = json.loads(path.read_text(encoding="utf-8"))
    for key in ("manifestTemplate", "target"):
        if key not in profile:
            raise RuntimeError(f"Deployment profile is missing {key}.")
    return profile


def repository_profile_name(repository: Path) -> str:
    path = repository / ".codereferee" / "validation.yaml"
    if not path.is_file():
        raise RuntimeError("No deployment profile supplied and .codereferee/validation.yaml is missing.")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    name = data.get("deploymentProfile") if isinstance(data, dict) else None
    if not isinstance(name, str):
        raise RuntimeError("validation.yaml requires deploymentProfile.")
    return name


def safe_name(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9-]+", "-", value.lower()).strip("-")
    if not cleaned:
        raise RuntimeError("requestId must include a letter or number.")
    return cleaned[:45]


def clone(url: str, branch: str | None, destination: Path) -> None:
    from multi_repository import validate_repository_url
    validate_repository_url(url)
    # Container builds need repository line endings, not the Windows user's
    # core.autocrlf=true checkout conversion (which breaks gradlew in Linux).
    command = ["git", "-c", "core.autocrlf=false", "clone", "--depth", "1"]
    if branch:
        command.extend(["--branch", branch])
    command.extend([url, str(destination)])
    run(command)


def apply_patch(repository: Path, patch_file: Path) -> None:
    from repository_patches import check_patch_file, check_patch_targets
    patch_file = patch_file.resolve()
    check_patch_file(patch_file)
    run(["git", "apply", "--check", str(patch_file)], cwd=repository)
    check_patch_targets(repository, patch_file, run)
    run(["git", "apply", str(patch_file)], cwd=repository)


VALIDATION_CONFIG = '.codereferee/validation.yaml'


def validation_config(repository: Path) -> dict | None:
    path = repository / VALIDATION_CONFIG
    if not path.is_file():
        return None
    try:
        return read_yaml(path)
    except ConfigurationRequired:
        return {'unreadable': True}


def _without_scaling(config: dict | None) -> dict:
    data = dict(config or {})
    data.pop('version', None)
    service = data.pop('service', None)
    if isinstance(service, dict):
        rest = {key: value for key, value in service.items() if key not in OVERRIDE_FIELDS}
        if rest:
            data['service'] = rest
    elif service is not None:
        data['service'] = service
    return data


def only_scaling_changed(repository: Path, before: dict | None) -> bool:
    """패치가 validation.yaml의 replicas·resources만 바꿨는가.

    패치 루프는 카오스나 부하에서 Fail이 난 뒤에만 돈다. 그 Fail까지 가려면 같은 코드가
    빌드와 테스트를 이미 통과했어야 한다. 코드가 그대로면 다시 돌려도 같은 결과라서
    검사 단계(petclinic 기준 5분)를 건너뛴다. 검증 명령이나 다른 설정이 바뀌면 다시 돈다.
    """
    status = run(['git', 'status', '--porcelain', '--untracked-files=all'], cwd=repository).stdout
    changed = {line[3:].strip().strip('"') for line in status.splitlines() if line.strip()}
    if changed != {VALIDATION_CONFIG}:
        return False
    after = validation_config(repository)
    if after is None or after.get('unreadable') or (before or {}).get('unreadable'):
        return False
    return _without_scaling(before) == _without_scaling(after)


def skipped_checks(before: dict | None) -> dict:
    return {'outcome': 'skipped', 'skipped_reason': 'scaling_only_patch', 'steps': [],
            'test_execution': 'reused_from_unpatched_commit',
            # repository_checks.check_plan과 같은 기준: 선언된 test 명령이 있는가.
            'verification_declared': 'test' in ((before or {}).get('verification') or {}) or 'test' in (before or {})}


def apply(manifest: str) -> None:
    for document in yaml.safe_load_all(manifest):
        if isinstance(document, dict) and document.get('kind') == 'Namespace':
            record_resource('namespaces', document['metadata']['name'])
    run(kubectl_command("apply", "-f", "-"), input_text=manifest)


def render_template(template: Path, namespace: str, image: str, profile: dict[str, Any]) -> str:
    """Render only Sandbox-owned placeholders; never reuse a repository secret."""
    api_replicas = profile.get("apiReplicas", 1)
    if not isinstance(api_replicas, int) or api_replicas < 1:
        raise RuntimeError("Profile apiReplicas must be a positive integer.")
    values = {
        "${NAMESPACE}": namespace,
        "${IMAGE}": image,
        "${API_REPLICAS}": str(api_replicas),
        "${DB_PASSWORD}": secrets.token_hex(24),
        "${BOOTSTRAP_PASSWORD}": secrets.token_hex(24),
    }
    rendered = template.read_text(encoding="utf-8")
    for placeholder, value in values.items():
        rendered = rendered.replace(placeholder, value)
    return rendered


def deployments_in(rendered: str) -> list[str]:
    return [item['metadata']['name'] for item in yaml.safe_load_all(rendered)
            if isinstance(item, dict) and item.get('kind') == 'Deployment']


def container_exited(diagnostics: dict | None) -> bool:
    """컨테이너가 떴다가 죽었는지. 이미지 풀 실패나 스케줄 실패와 구분한다.

    기동 중 설정 때문에 죽은 앱은 Started 뒤에 0 이 아닌 코드로 끝나고 CrashLoopBackOff
    로 들어간다. 반면 이미지를 못 받거나 노드에 자리가 없으면 컨테이너가 시작조차 하지
    않으므로 설정 이야기를 꺼낼 근거가 없다.
    """
    for pod in (diagnostics or {}).get('pods', []):
        for container in pod.get('containers', []):
            if container.get('waiting_reason') == 'CrashLoopBackOff':
                return True
            for key in ('last_terminated', 'terminated'):
                if ((container.get(key) or {}).get('exit_code') or 0) != 0:
                    return True
    return False


def wait_rollout(namespace: str, deployment: str, timeout: int) -> None:
    run(kubectl_command("rollout", "status", f"deployment/{deployment}", "-n", namespace, f"--timeout={timeout}s"))


def delete_namespace(namespace: str) -> bool:
    from namespace_cleanup import delete_namespace_confirmed
    return delete_namespace_confirmed(namespace)


def run(command: list[str], *, cwd: Path | None = None, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    buildx_config = RUNTIME_ROOT / "buildx"
    buildx_config.mkdir(parents=True, exist_ok=True)
    environment = kubectl_environment()
    environment['PYTHONIOENCODING'] = 'utf-8'
    # Keep Docker Buildx state out of a developer's shared home directory.
    environment["BUILDX_CONFIG"] = str(buildx_config)
    phase = 'prepare'
    if command[0] == 'git':
        phase = 'clone'
    elif command[:2] == ['docker', 'build']:
        phase = 'image_build'
    elif 'rollout' in command:
        phase = 'rollout'
    record_phase(phase)
    completed = subprocess.run(command, cwd=cwd, input=input_text, text=True, encoding='utf-8', errors='replace', capture_output=True,
                               env=environment, timeout=remaining_timeout(600, phase))
    if completed.returncode:
        message = completed.stderr.strip() or completed.stdout.strip() or "command failed"
        static_configuration = re.search(
            r'(?:^|\s)Error: (CODEREFEREE_STATIC_CONFIGURATION_REQUIRED:[^\r\n]+)', message)
        if command[:2] == ['docker', 'build'] and static_configuration:
            raise ConfigurationRequired(static_configuration.group(1))
        raise RuntimeError(f"{' '.join(command[:3])}: {message}")
    return completed


if __name__ == "__main__":
    raise SystemExit(main())
