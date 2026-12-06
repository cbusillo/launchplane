import hashlib
import json
import re

from typing import Any, Literal

import click
import yaml

from control_plane.dokploy import api
from control_plane.dokploy.source import DokployTargetDefinition
from control_plane.integration_readback import INTEGRATION_READBACK_PASSED_PATH
from control_plane.contracts.runtime_identity import RuntimeIdentity, runtime_identity_env
from control_plane.preview_gateway import (
    PREVIEW_EVENTED_PORT,
    PREVIEW_GATEWAY_PROGRAM,
    PREVIEW_GATEWAY_SERVICE,
    preview_backend_alias,
)

TESTING_CONNECTION_CSP = (
    "default-src 'self' data: blob:; script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
    "style-src 'self' 'unsafe-inline'; connect-src 'self'; form-action 'self'; frame-src 'self'"
)
DEFAULT_DATA_WORKFLOW_SSH_DIR = "/home/ubuntu/.ssh"

DOKPLOY_COMPOSE_METADATA_LABELS = frozenset(
    {
        "dokploy.organization.id",
        "dokploy.project.id",
        "dokploy.project",
        "dokploy.environment.id",
        "dokploy.environment",
        "dokploy.application.id",
        "dokploy.application",
        "dokploy.service",
    }
)


def discard_unused_dokploy_network(actual: dict[str, Any], *, expected: dict[str, Any]) -> None:
    networks = actual.get("networks")
    expected_networks = expected.get("networks", {})
    services = actual.get("services")
    if (
        not isinstance(networks, dict)
        or not isinstance(expected_networks, dict)
        or "dokploy-network" in expected_networks
        or not isinstance(network := networks.get("dokploy-network"), dict)
        or set(network) != {"external"}
        or network["external"] is not True
        or not isinstance(services, dict)
        or not services
        or any(
            not isinstance(service, dict)
            or not isinstance(service.get("networks", []), (list, dict))
            or "dokploy-network" in service.get("networks", [])
            for service in services.values()
        )
    ):
        return
    networks.pop("dokploy-network")
    if not networks and "networks" not in expected:
        actual.pop("networks")


ODOO_DEFAULT_WORKERS = 6


def lane_odoo_workers(environment: dict[str, str]) -> int:
    try:
        return int(environment.get("ODOO_WORKERS") or ODOO_DEFAULT_WORKERS)
    except ValueError:
        raise click.ClickException("ODOO_WORKERS must be an integer.") from None


ODOO_RAW_COMPOSE_REQUIRED_SERVICES = ("web", "database", "script-runner")
ODOO_DATABASE_DATA_DIRECTORY = "/var/lib/postgresql/data"
ODOO_DATABASE_IMAGE = (
    "postgres:17-trixie@sha256:97fb53376be3e4fb1a8a61421daa69dcc3bf2fa39bda3259f5245f9a455af1a9"
)
ODOO_SCRIPT_RUNNER_HEALTHCHECK_COMMAND = (
    "test -x /odoo/odoo-bin && test -f /volumes/scripts/run_odoo_data_workflows.py"
)


def _traefik_route_name(*, domain_host: str) -> str:
    normalized_host = domain_host.strip().lower()
    host_slug = re.sub(r"[^a-z0-9]+", "-", normalized_host).strip("-")
    if not host_slug:
        raise click.ClickException("Traefik route rendering requires a domain host.")
    host_hash = hashlib.sha1(normalized_host.encode("utf-8")).hexdigest()[:8]
    return f"launchplane-odoo-web-{host_slug[:48]}-{host_hash}"


def _render_odoo_web_traefik_labels(
    *,
    domain_hosts: tuple[str, ...],
    runtime_port: int,
    domain_certificate_type: Literal["none", "letsencrypt"],
    isolated_testing: bool = False,
    evented_port: int | None = None,
) -> str:
    if not domain_hosts:
        return ""
    if runtime_port <= 0:
        raise click.ClickException("Odoo Traefik label rendering requires a positive port.")
    lines: list[str] = [
        "    networks:",
        "      - default",
        "      - dokploy-network",
        "    labels:",
        '      - "traefik.enable=true"',
        '      - "traefik.docker.network=dokploy-network"',
    ]
    seen_hosts: set[str] = set()
    for raw_domain_host in domain_hosts:
        domain_host = raw_domain_host.strip().lower()
        if not domain_host or domain_host in seen_hosts:
            continue
        if "`" in domain_host:
            raise click.ClickException(
                f"Odoo Traefik label rendering received an invalid domain host: {domain_host}"
            )
        seen_hosts.add(domain_host)
        route_name = _traefik_route_name(domain_host=domain_host)
        host_rule = f"Host(`{domain_host}`)"
        routes = [(route_name, host_rule, runtime_port)]
        if evented_port is not None:
            routes.append(
                (
                    route_name + "-websocket",
                    host_rule + " && (Path(`/websocket`) || PathPrefix(`/websocket/`))",
                    evented_port,
                )
            )
        for router_name, rule, port in routes:
            lines.extend(
                [
                    f'      - "traefik.http.routers.{router_name}-web.rule={rule}"',
                    f'      - "traefik.http.routers.{router_name}-web.entrypoints=web"',
                    f'      - "traefik.http.routers.{router_name}-web.service={router_name}-web"',
                    f'      - "traefik.http.routers.{router_name}-web.middlewares=redirect-to-https@file"',
                    f'      - "traefik.http.services.{router_name}-web.loadbalancer.server.port={port}"',
                    f'      - "traefik.http.routers.{router_name}-websecure.rule={rule}"',
                    f'      - "traefik.http.routers.{router_name}-websecure.entrypoints=websecure"',
                    f'      - "traefik.http.routers.{router_name}-websecure.service={router_name}-websecure"',
                    f'      - "traefik.http.routers.{router_name}-websecure.tls=true"',
                ]
            )
            if isolated_testing:
                middleware = router_name + "-copy-connections"
                lines.extend(
                    [
                        f'      - "traefik.http.middlewares.{middleware}.headers.contentsecuritypolicy={TESTING_CONNECTION_CSP}"',
                        f'      - "traefik.http.routers.{router_name}-websecure.middlewares={middleware}"',
                    ]
                )
            if domain_certificate_type == "letsencrypt":
                lines.append(
                    f'      - "traefik.http.routers.{router_name}-websecure.tls.certresolver=letsencrypt"'
                )
            lines.append(
                f'      - "traefik.http.services.{router_name}-websecure.loadbalancer.server.port={port}"'
            )
    return "\n".join(lines) + "\n"


ODOO_WEB_CONFIG_PATH = "/tmp/platform.odoo.conf"
ODOO_WEB_START_COMMAND = f"python3 /volumes/scripts/run_odoo_startup.py -c {ODOO_WEB_CONFIG_PATH}"
_ODOO_WEB_START_COMMAND = "${ODOO_WEB_COMMAND:-" + ODOO_WEB_START_COMMAND + "}"


def _odoo_web_command(*, hold_until_integration_readback: bool) -> str:
    if not hold_until_integration_readback:
        return _ODOO_WEB_START_COMMAND
    # Web applies the instance overrides payload when it starts, so it waits until the
    # data-workflow schedule has passed the read-back for this database and this exact
    # payload. `$$` is Compose's escape for a `$` the container shell expands.
    passed = INTEGRATION_READBACK_PASSED_PATH
    return (
        "expected=$$(printf '%s\\n%s' \"$${ODOO_DB_NAME:-}\" "
        '"$${ODOO_INSTANCE_OVERRIDES_PAYLOAD_B64:-}"'
        ' | sha256sum | cut -d " " -f 1); '
        f'if [ "$$(cat {passed} 2>/dev/null)" != "$$expected" ]; then '
        'echo "[launchplane] web waits for the integration read-back to pass"; fi; '
        f'while [ "$$(cat {passed} 2>/dev/null)" != "$$expected" ]; do sleep 5; done; '
        f"exec {_ODOO_WEB_START_COMMAND}"
    )


def held_odoo_web_container_command() -> list[str]:
    created_by_compose = (
        _odoo_web_command(hold_until_integration_readback=True)
        .replace(_ODOO_WEB_START_COMMAND, ODOO_WEB_START_COMMAND)
        .replace("$$", "$")
    )
    return ["/bin/sh", "-lc", created_by_compose]


def render_odoo_raw_compose_file(
    *,
    image_reference: str,
    hold_web_until_integration_readback: bool,
    domain_hosts: tuple[str, ...] = (),
    runtime_port: int = 8069,
    publish_host_ports: bool = True,
    mount_workflow_ssh: bool = True,
    protect_workflow_ssh: bool = False,
    isolated_testing: bool = False,
    private_backend_alias: str = "",
    domain_certificate_type: Literal["none", "letsencrypt"] = "none",
    preview_filestore: dict[str, object] | None = None,
    preview_identity: RuntimeIdentity | None = None,
    workers: int | None = None,
    include_max_locks_per_transaction: bool = False,
) -> str:
    if preview_identity is not None and (
        publish_host_ports
        or runtime_port == PREVIEW_EVENTED_PORT
        or mount_workflow_ssh
        or preview_identity.environment_kind != "preview"
        or not preview_identity.preview_generation_id
        or not preview_identity.preview_id
    ):
        raise ValueError("A preview gateway requires a bound private preview generation.")
    if preview_filestore is not None and (publish_host_ports or mount_workflow_ssh):
        raise ValueError("A preview filestore requires private ports and no source identity.")
    if protect_workflow_ssh and not mount_workflow_ssh:
        raise ValueError("Protected workflow SSH requires its source mount.")
    if private_backend_alias and (
        not isolated_testing
        or domain_hosts
        or not re.fullmatch(r"lp-testing-[a-f0-9]{32}", private_backend_alias)
    ):
        raise ValueError("A private backend requires an unrouted, isolated testing namespace.")
    normalized_image_reference = image_reference.strip()
    if isolated_testing and (
        publish_host_ports or mount_workflow_ssh or not hold_web_until_integration_readback
    ):
        raise ValueError("Isolated testing must hold web without host ports or SSH mounts.")
    if not normalized_image_reference:
        raise click.ClickException(
            "Odoo raw compose rendering requires a non-empty image reference."
        )
    rendered_image_reference = json.dumps(normalized_image_reference)
    web_command = _odoo_web_command(
        hold_until_integration_readback=hold_web_until_integration_readback
    )
    if hold_web_until_integration_readback:
        web_command = json.dumps(web_command)
    if workers is not None and workers < 0:
        raise click.ClickException("Odoo workers cannot be negative.")
    odoo_serves_websocket_on_evented_port = (
        ODOO_DEFAULT_WORKERS if workers is None else workers
    ) != 0
    evented_backend_port = (
        PREVIEW_EVENTED_PORT if odoo_serves_websocket_on_evented_port else runtime_port
    )
    web_route_labels = _render_odoo_web_traefik_labels(
        domain_hosts=domain_hosts,
        runtime_port=runtime_port,
        domain_certificate_type=domain_certificate_type,
        isolated_testing=isolated_testing,
        evented_port=PREVIEW_EVENTED_PORT
        if preview_identity is not None or odoo_serves_websocket_on_evented_port
        else None,
    )
    web_host_ports = ""
    if publish_host_ports:
        web_host_ports = """    ports:
      - "${ODOO_WEB_HOST_PORT:-8069}:8069"
      - "${ODOO_LONGPOLL_HOST_PORT:-8072}:8072"
"""
    workflow_ssh_mounts = ""
    if mount_workflow_ssh:
        if not protect_workflow_ssh:
            workflow_ssh_mounts += f"      - ${{DATA_WORKFLOW_SSH_DIR:-{DEFAULT_DATA_WORKFLOW_SSH_DIR}}}:/home/ubuntu/.ssh:ro\n"
        workflow_ssh_mounts += (
            f"      - ${{DATA_WORKFLOW_SSH_DIR:-{DEFAULT_DATA_WORKFLOW_SSH_DIR}}}:/root/.ssh:ro\n"
        )
    workflow_security = (
        '    security_opt: ["no-new-privileges:true"]' if protect_workflow_ssh else ""
    )
    # Dokploy adds `default` to domain-enabled services. Make that very network
    # private for testing, so provider conversion cannot add an outbound bridge.
    web_networks = "    networks: [default]" if isolated_testing and not domain_hosts else ""
    if private_backend_alias:
        web_route_labels = '    labels:\n      - "traefik.enable=false"\n'
        web_networks = (
            "    networks:\n      default: {}\n      dokploy-network:\n"
            + "        aliases: ["
            + json.dumps(private_backend_alias)
            + "]"
        )
    private_network = "    networks: [default]" if isolated_testing else ""
    testing_networks = "  default:\n    internal: true\n" if isolated_testing else ""
    web_extra_hosts = (
        ""
        if isolated_testing or not publish_host_ports
        else '    extra_hosts:\n      - "host.docker.internal:host-gateway"\n'
    )
    workers_setting = f"${{ODOO_WORKERS:-{ODOO_DEFAULT_WORKERS}}}"
    database_lock_setting = (
        "      - -c\n      - max_locks_per_transaction=${POSTGRES_MAX_LOCKS_PER_TRANSACTION:-64}\n"
        if include_max_locks_per_transaction
        else ""
    )
    cron_threads = '"0"' if isolated_testing else "${ODOO_MAX_CRON_THREADS:-2}"
    extra_secrets = (
        "" if isolated_testing else "secrets:\n  github_token:\n    environment: GITHUB_TOKEN\n"
    )
    # Keep this intentionally close to odoo-devkit/docker-compose.yml. Launchplane
    # renders the image reference directly so Dokploy git checkout state cannot
    # decide what Odoo artifact is deployed.
    compose_file = f"""x-odoo-base: &odoo-base
  image: {rendered_image_reference}
  pull_policy: always
  restart: unless-stopped
  env_file:
    - path: .env
      required: false

x-odoo-env: &odoo-env
  ODOO_STACK_NAME: ${{ODOO_STACK_NAME:-}}
  ODOO_PROJECT_NAME: ${{ODOO_PROJECT_NAME:-}}
  PLATFORM_CONTEXT: ${{PLATFORM_CONTEXT:-}}
  PLATFORM_INSTANCE: ${{PLATFORM_INSTANCE:-}}
  ODOO_DB_HOST: database
  ODOO_DB_PORT: "5432"
  ODOO_DB_NAME: ${{ODOO_DB_NAME:?missing}}
  ODOO_DB_USER: ${{ODOO_DB_USER:?missing}}
  ODOO_DB_PASSWORD: ${{ODOO_DB_PASSWORD:?missing}}
  ODOO_FILESTORE_PATH: ${{ODOO_FILESTORE_PATH:-/volumes/data/filestore}}
  ODOO_ADMIN_LOGIN: ${{ODOO_ADMIN_LOGIN:-}}
  ODOO_ADMIN_PASSWORD: ${{ODOO_ADMIN_PASSWORD:-}}
  ODOO_DB_MAXCONN: ${{ODOO_DB_MAXCONN:-44}}
  ODOO_MAX_CRON_THREADS: {cron_threads}
  ODOO_WORKERS: {workers_setting}
  ODOO_LIMIT_TIME_CPU: ${{ODOO_LIMIT_TIME_CPU:-600}}
  ODOO_LIMIT_TIME_REAL: ${{ODOO_LIMIT_TIME_REAL:-1800}}
  ODOO_LIMIT_TIME_REAL_CRON: ${{ODOO_LIMIT_TIME_REAL_CRON:-1800}}
  ODOO_LIMIT_MEMORY_SOFT: ${{ODOO_LIMIT_MEMORY_SOFT:-671088640}}
  ODOO_LIMIT_MEMORY_HARD: ${{ODOO_LIMIT_MEMORY_HARD:-805306368}}
  ODOO_DEV_MODE: ${{ODOO_DEV_MODE:-}}
  ODOO_INSTALL_MODULES: ${{ODOO_INSTALL_MODULES:-}}
  ODOO_UPDATE_MODULES: ${{ODOO_UPDATE_MODULES:-AUTO}}
  ODOO_INSTANCE_OVERRIDES_PAYLOAD_B64: ${{ODOO_INSTANCE_OVERRIDES_PAYLOAD_B64:-}}
  LAUNCHPLANE_INSTANCE_OVERRIDES_REQUIRED: ${{LAUNCHPLANE_INSTANCE_OVERRIDES_REQUIRED:-}}
  LAUNCHPLANE_WEBSITE_BOOTSTRAP_REQUIRED: ${{LAUNCHPLANE_WEBSITE_BOOTSTRAP_REQUIRED:-}}
  ODOO_ADDONS_PATH: ${{ODOO_ADDONS_PATH:-/opt/project/addons,/opt/extra_addons,/opt/launchplane/addons,/opt/enterprise,/odoo/addons}}
  ODOO_SERVER_WIDE_MODULES: ${{ODOO_SERVER_WIDE_MODULES:-base,web,launchplane_runtime_health}}
  ODOO_DATA_WORKFLOW_LOCK_FILE: ${{ODOO_DATA_WORKFLOW_LOCK_FILE:-/volumes/data/.data_workflow_in_progress}}
  ODOO_DATA_WORKFLOW_LOCK_TIMEOUT_SECONDS: ${{ODOO_DATA_WORKFLOW_LOCK_TIMEOUT_SECONDS:-7200}}
  IMAGE_ODOO_ENTERPRISE_LOCATION: /volumes/enterprise_disabled
  IMAGE_EXTRA_ADDONS_LOCATION: /opt/extra_addons

x-healthcheck-defaults: &healthcheck-defaults
  interval: 30s
  timeout: 5s

name: ${{ODOO_PROJECT_NAME:-odoo}}
services:
  web:
    <<: *odoo-base
{web_networks}
    command:
      - /bin/sh
      - -lc
      - {web_command}
    volumes:
      - odoo_data:/volumes/data
      - odoo_logs:/volumes/logs
{web_host_ports.rstrip()}
    environment:
      <<: *odoo-env
    healthcheck:
      <<: *healthcheck-defaults
      test: >-
        curl -fsS http://127.0.0.1:${{ODOO_HTTP_PORT:-8069}}/web/health || exit 1
      retries: 5
      start_period: 20s
{web_extra_hosts.rstrip()}
{web_route_labels}

  database:
    image: {ODOO_DATABASE_IMAGE}
{private_network}
    restart: unless-stopped
    ulimits:
      nofile:
        soft: ${{POSTGRES_ULIMIT_NOFILE_SOFT:-8192}}
        hard: ${{POSTGRES_ULIMIT_NOFILE_HARD:-8192}}
    command:
      - postgres
      - -c
      - max_connections=${{POSTGRES_MAX_CONNECTIONS:-100}}
      - -c
      - max_files_per_process=${{POSTGRES_MAX_FILES_PER_PROCESS:-4096}}
      - -c
      - shared_buffers=${{POSTGRES_SHARED_BUFFERS:-1GB}}
      - -c
      - effective_cache_size=${{POSTGRES_EFFECTIVE_CACHE_SIZE:-4GB}}
      - -c
      - work_mem=${{POSTGRES_WORK_MEM:-32MB}}
      - -c
      - maintenance_work_mem=${{POSTGRES_MAINTENANCE_WORK_MEM:-256MB}}
      - -c
      - max_wal_size=${{POSTGRES_MAX_WAL_SIZE:-1GB}}
      - -c
      - min_wal_size=${{POSTGRES_MIN_WAL_SIZE:-80MB}}
      - -c
      - checkpoint_timeout=${{POSTGRES_CHECKPOINT_TIMEOUT:-5min}}
      - -c
      - random_page_cost=${{POSTGRES_RANDOM_PAGE_COST:-4}}
      - -c
      - effective_io_concurrency=${{POSTGRES_EFFECTIVE_IO_CONCURRENCY:-1}}
{database_lock_setting}    volumes:
      - odoo_db:{ODOO_DATABASE_DATA_DIRECTORY}
    environment:
      - POSTGRES_DB=postgres
      - POSTGRES_PASSWORD=${{ODOO_DB_PASSWORD}}
      - POSTGRES_USER=${{ODOO_DB_USER}}
    healthcheck:
      <<: *healthcheck-defaults
      test: >-
        pg_isready -U $$POSTGRES_USER -d $$POSTGRES_DB -h 127.0.0.1 -p 5432
      retries: 5
      start_period: 10s

  script-runner:
    <<: *odoo-base
{workflow_security}
{private_network}
    volumes:
      - odoo_data:/volumes/data
      - odoo_logs:/volumes/logs
{workflow_ssh_mounts.rstrip()}
    command: tail -f /dev/null
    working_dir: /opt/project
    shm_size: "2gb"
    healthcheck:
      <<: *healthcheck-defaults
      test: >-
        {ODOO_SCRIPT_RUNNER_HEALTHCHECK_COMMAND}
      retries: 3
      start_period: 10s
    environment:
      <<: *odoo-env
      CHROMIUM_BIN: /usr/bin/chromium
      CHROMIUM_FLAGS: >-
        --headless=new --no-sandbox --disable-gpu --disable-dev-shm-usage
        --disable-software-rasterizer --window-size=1920,1080 --no-first-run
        --no-default-browser-check
        --disable-features=TranslateUI,site-per-process,IsolateOrigins,BlockInsecurePrivateNetworkRequests

volumes:
  odoo_data:
    name: ${{ODOO_DATA_VOLUME:?missing}}
  odoo_logs:
    name: ${{ODOO_LOG_VOLUME:?missing}}
  odoo_db:
    name: ${{ODOO_DB_VOLUME:?missing}}
  testkit_db:
  testkit_data:
  testkit_logs:

{extra_secrets}

networks:
{testing_networks.rstrip()}
  dokploy-network:
    external: true
"""
    if preview_filestore is None and preview_identity is None:
        return compose_file
    compose = yaml.safe_load(compose_file)
    if preview_filestore is not None:
        compose["volumes"]["odoo_filestore"] = preview_filestore
        for service in ("web", "script-runner"):
            compose["services"][service]["volumes"].append(
                {
                    "type": "volume",
                    "source": "odoo_filestore",
                    "target": "/volumes/data/filestore/${ODOO_DB_NAME:?missing}",
                    "volume": {"nocopy": True},
                }
            )
    if preview_identity is not None:
        web = compose["services"]["web"]
        web["networks"] = {
            "default": {
                "aliases": [
                    preview_backend_alias(
                        runtime_identity_env(preview_identity)["LAUNCHPLANE_RUNTIME_IDENTITY_JSON"]
                    )
                ]
            },
            "dokploy-network": {},
        }
        compose["services"][PREVIEW_GATEWAY_SERVICE] = {
            "image": normalized_image_reference,
            "pull_policy": "always",
            "restart": "unless-stopped",
            "entrypoint": ["/venv/bin/python3", "-I", "-S", "-c"],
            "command": [
                PREVIEW_GATEWAY_PROGRAM.replace("$", "$$"),
                str(runtime_port),
                str(evented_backend_port),
            ],
            "environment": {
                "LAUNCHPLANE_RUNTIME_IDENTITY_JSON": runtime_identity_env(preview_identity)[
                    "LAUNCHPLANE_RUNTIME_IDENTITY_JSON"
                ]
            },
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "networks": ["default", "dokploy-network"],
            "labels": web.pop("labels", []),
        }
        web["labels"] = ["traefik.enable=false"]
    return yaml.safe_dump(compose, sort_keys=False)


_COMPOSE_DEFAULT_PATTERN = re.compile(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*):-([^}]*)\}")


def odoo_compose_template_defaults() -> dict[str, str]:
    """Each env key the Odoo compose template gives exactly one default, with that default.

    A key the template reads with two different defaults is left out, so no caller
    treats either one as the value the lane would get.
    """
    compose_file = render_odoo_raw_compose_file(
        image_reference="template-defaults",
        hold_web_until_integration_readback=False,
        include_max_locks_per_transaction=True,
    )
    defaults: dict[str, set[str]] = {}
    for key, default in _COMPOSE_DEFAULT_PATTERN.findall(compose_file):
        defaults.setdefault(key, set()).add(default)
    return {key: next(iter(values)) for key, values in defaults.items() if len(values) == 1}


def compose_file_sha256(compose_file: str) -> str:
    return hashlib.sha256(compose_file.encode("utf-8")).hexdigest()


def _compose_file_has_required_service(*, compose_file: str, service_name: str) -> bool:
    return f"\n  {service_name}:" in f"\n{compose_file}"


def validate_odoo_raw_compose_file(*, compose_file: str) -> None:
    missing_services = [
        service_name
        for service_name in ODOO_RAW_COMPOSE_REQUIRED_SERVICES
        if not _compose_file_has_required_service(
            compose_file=compose_file, service_name=service_name
        )
    ]
    if missing_services:
        raise click.ClickException(
            "Odoo raw compose file is missing required services: " + ", ".join(missing_services)
        )


def update_dokploy_target_source(
    *,
    host: str,
    token: str,
    target_definition: DokployTargetDefinition,
    target_payload: api.JsonObject,
) -> None:
    if target_definition.target_type != "compose":
        raise click.ClickException(
            "Live target source sync currently supports compose targets only. "
            f"Configured={target_definition.target_type}."
        )

    environment_id = str(target_payload.get("environmentId") or "").strip()
    target_name = str(target_payload.get("name") or target_definition.target_name or "").strip()
    source_type = (
        target_definition.source_type.strip() or str(target_payload.get("sourceType") or "").strip()
    )
    compose_path = (
        target_definition.compose_path.strip()
        or str(target_payload.get("composePath") or "").strip()
    )
    custom_git_url = (
        target_definition.custom_git_url.strip()
        or str(target_payload.get("customGitUrl") or "").strip()
    )
    custom_git_branch = (
        target_definition.custom_git_branch.strip()
        or str(target_payload.get("customGitBranch") or "").strip()
    )
    custom_git_ssh_key_id = str(target_payload.get("customGitSSHKeyId") or "").strip()
    trigger_type = str(target_payload.get("triggerType") or "push").strip() or "push"
    raw_watch_paths = target_payload.get("watchPaths")
    watch_paths = list(target_definition.watch_paths) or api._string_items(raw_watch_paths)
    watch_path_values: list[api.JsonValue] = []
    watch_path_values.extend(watch_paths)
    auto_deploy = bool(target_payload.get("autoDeploy"))
    enable_submodules = (
        target_definition.enable_submodules
        if target_definition.enable_submodules is not None
        else bool(target_payload.get("enableSubmodules"))
    )

    if not environment_id:
        raise click.ClickException(
            f"Dokploy target {target_definition.context}/{target_definition.instance} is missing environmentId in the live payload."
        )
    if not target_name:
        raise click.ClickException(
            f"Dokploy target {target_definition.context}/{target_definition.instance} is missing name in the live payload."
        )
    if not source_type:
        raise click.ClickException(
            f"Dokploy target {target_definition.context}/{target_definition.instance} requires source_type before live source sync."
        )
    if source_type != "git":
        raise click.ClickException(
            f"Live target source sync currently supports source_type=git only. Configured={source_type}."
        )
    if not custom_git_url:
        raise click.ClickException(
            f"Dokploy target {target_definition.context}/{target_definition.instance} requires custom_git_url before live source sync."
        )
    if not custom_git_branch:
        raise click.ClickException(
            f"Dokploy target {target_definition.context}/{target_definition.instance} requires custom_git_branch before live source sync."
        )
    if not compose_path:
        raise click.ClickException(
            f"Dokploy target {target_definition.context}/{target_definition.instance} requires compose_path before live source sync."
        )

    payload: api.JsonObject = {
        "composeId": target_definition.target_id,
        "name": target_name,
        "environmentId": environment_id,
        "sourceType": source_type,
        "autoDeploy": auto_deploy,
        "composePath": compose_path,
        "customGitUrl": custom_git_url,
        "customGitBranch": custom_git_branch,
        "enableSubmodules": enable_submodules,
        "triggerType": trigger_type,
        "watchPaths": watch_path_values,
    }
    if custom_git_ssh_key_id:
        payload["customGitSSHKeyId"] = custom_git_ssh_key_id

    api.dokploy_request(
        host=host,
        token=token,
        path="/api/compose.update",
        method="POST",
        payload=payload,
    )


def sync_dokploy_compose_raw_source(
    *,
    host: str,
    token: str,
    compose_id: str,
    compose_name: str,
    target_payload: api.JsonObject,
    compose_file: str,
) -> dict[str, str]:
    normalized_compose_id = compose_id.strip()
    normalized_compose_name = compose_name.strip() or str(target_payload.get("name") or "").strip()
    environment_id = str(target_payload.get("environmentId") or "").strip()
    if not normalized_compose_id:
        raise click.ClickException("Raw compose source sync requires a non-empty compose id.")
    if not normalized_compose_name:
        raise click.ClickException(
            f"Raw compose source sync for {normalized_compose_id} requires a non-empty compose name."
        )
    if not environment_id:
        raise click.ClickException(
            f"Raw compose source sync for {normalized_compose_name} is missing environmentId in the live payload."
        )
    validate_odoo_raw_compose_file(compose_file=compose_file)

    expected_sha256 = compose_file_sha256(compose_file)
    existing_source_type = str(target_payload.get("sourceType") or "").strip()
    existing_compose_path = str(target_payload.get("composePath") or "").strip()
    existing_compose_file = str(target_payload.get("composeFile") or "")
    if (
        existing_source_type == "raw"
        and existing_compose_path == "docker-compose.yml"
        and compose_file_sha256(existing_compose_file) == expected_sha256
    ):
        return _build_raw_compose_evidence(
            source_type=existing_source_type,
            compose_file=compose_file,
            changed=False,
        )

    api.dokploy_request(
        host=host,
        token=token,
        path="/api/compose.update",
        method="POST",
        payload={
            "composeId": normalized_compose_id,
            "name": normalized_compose_name,
            "environmentId": environment_id,
            "sourceType": "raw",
            "composePath": "docker-compose.yml",
            "autoDeploy": bool(target_payload.get("autoDeploy")),
            "composeFile": compose_file,
        },
    )
    refreshed_payload = api.fetch_dokploy_target_payload(
        host=host,
        token=token,
        target_type="compose",
        target_id=normalized_compose_id,
    )
    refreshed_source_type = str(refreshed_payload.get("sourceType") or "").strip()
    refreshed_compose_path = str(refreshed_payload.get("composePath") or "").strip()
    refreshed_compose_file = str(refreshed_payload.get("composeFile") or "")
    if refreshed_source_type != "raw":
        raise click.ClickException(
            f"Dokploy compose {normalized_compose_name} did not retain sourceType=raw after update. "
            f"Live sourceType={refreshed_source_type or '<empty>'}."
        )
    if refreshed_compose_path != "docker-compose.yml":
        raise click.ClickException(
            f"Dokploy compose {normalized_compose_name} did not retain composePath=docker-compose.yml after raw update. "
            f"Live composePath={refreshed_compose_path or '<empty>'}."
        )
    if compose_file_sha256(refreshed_compose_file) != expected_sha256:
        raise click.ClickException(
            f"Dokploy compose {normalized_compose_name} did not retain the Launchplane-rendered raw compose content."
        )
    validate_odoo_raw_compose_file(compose_file=refreshed_compose_file)
    return _build_raw_compose_evidence(
        source_type=refreshed_source_type,
        compose_file=refreshed_compose_file,
        changed=True,
    )


class DokployComposeDomainRoutePreflightError(click.ClickException):
    """The route operation failed before attempting a provider write."""


def compose_web_domain_route_payload(
    *,
    compose_id: str,
    domain_host: str,
    runtime_port: int,
    certificate_type: str = "none",
    service_name: str = "web",
) -> api.JsonObject:
    return {
        "host": domain_host,
        "path": "/",
        "internalPath": "/",
        "port": runtime_port,
        "https": True,
        "applicationId": None,
        "certificateType": certificate_type,
        "customCertResolver": None,
        "composeId": compose_id,
        "serviceName": service_name,
        "domainType": "compose",
        "previewDeploymentId": None,
        "stripPath": False,
    }


def ensure_compose_web_domain_route(
    *,
    host: str,
    token: str,
    compose_id: str,
    domain_host: str,
    runtime_port: int,
    certificate_type: str = "none",
    service_name: str = "web",
) -> str:
    normalized_compose_id = compose_id.strip()
    normalized_domain_host = domain_host.strip()
    if not normalized_compose_id:
        raise DokployComposeDomainRoutePreflightError(
            "Compose domain route reconciliation requires a compose id."
        )
    if not normalized_domain_host:
        raise DokployComposeDomainRoutePreflightError(
            "Compose domain route reconciliation requires a domain host."
        )
    if runtime_port <= 0:
        raise DokployComposeDomainRoutePreflightError(
            "Compose domain route reconciliation requires a positive port."
        )
    normalized_certificate_type = certificate_type.strip() or "none"

    try:
        raw_domains = api.dokploy_request(
            host=host,
            token=token,
            path="/api/domain.byComposeId",
            query={"composeId": normalized_compose_id},
        )
    except Exception as error:
        message = "Compose domain route lookup failed before the route write."
        if isinstance(error, api.DokployRequestFailed) and error.status_code is not None:
            message += f" Provider HTTP status: {error.status_code}."
        raise DokployComposeDomainRoutePreflightError(message) from error
    if not isinstance(raw_domains, list):
        raise DokployComposeDomainRoutePreflightError(
            "Compose domain route lookup returned an invalid response."
        )
    domains = raw_domains
    existing: api.JsonObject | None = None
    for raw_domain in domains:
        domain = api.as_json_object(raw_domain)
        if domain is None:
            continue
        if str(domain.get("host") or "").strip() == normalized_domain_host:
            existing = domain
            break

    payload = compose_web_domain_route_payload(
        compose_id=normalized_compose_id,
        domain_host=normalized_domain_host,
        runtime_port=runtime_port,
        certificate_type=normalized_certificate_type,
        service_name=service_name,
    )
    if existing is not None:
        domain_id = str(existing.get("domainId") or "").strip()
        if not domain_id:
            raise DokployComposeDomainRoutePreflightError(
                f"Dokploy domain {normalized_domain_host} is missing domainId."
            )
        api.dokploy_request(
            host=host,
            token=token,
            path="/api/domain.update",
            method="POST",
            payload={"domainId": domain_id, **payload},
        )
        return domain_id

    created = api.dokploy_request(
        host=host,
        token=token,
        path="/api/domain.create",
        method="POST",
        payload=payload,
    )
    created_domain = api.as_json_object(created)
    domain_id = str((created_domain or {}).get("domainId") or "").strip()
    if not domain_id:
        raise click.ClickException(
            f"Dokploy domain create returned no domainId for {normalized_domain_host}."
        )
    return domain_id


def fetch_dokploy_converted_compose_file(
    *,
    host: str,
    token: str,
    compose_id: str,
) -> str:
    normalized_compose_id = compose_id.strip()
    if not normalized_compose_id:
        raise click.ClickException("Converted compose fetch requires a compose id.")
    payload = api.dokploy_request(
        host=host,
        token=token,
        path="/api/compose.getConvertedCompose",
        query={"composeId": normalized_compose_id},
    )
    if isinstance(payload, str):
        return payload
    payload_as_object = api.as_json_object(payload)
    if payload_as_object is not None:
        for key_name in ("composeFile", "compose", "content", "raw"):
            value = payload_as_object.get(key_name)
            if isinstance(value, str):
                return value
    raise click.ClickException("Dokploy converted compose response did not include compose text.")


def _build_raw_compose_evidence(
    *, source_type: str, compose_file: str, changed: bool
) -> dict[str, str]:
    return {
        "source_type": source_type,
        "compose_sha256": compose_file_sha256(compose_file),
        "compose_bytes": str(len(compose_file.encode("utf-8"))),
        "compose_path": "docker-compose.yml",
        "required_services": ",".join(ODOO_RAW_COMPOSE_REQUIRED_SERVICES),
        "changed": "true" if changed else "false",
    }
