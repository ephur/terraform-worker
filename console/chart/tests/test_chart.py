"""
Rendered-manifest tests for the console chart.

They run `helm template` (helm on PATH, or HELM) and assert on the objects it
renders: `pytest chart/tests -p no:cacheprovider --no-cov` from console/.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

CHART = Path(__file__).resolve().parent.parent
HELM = os.environ.get("HELM") or shutil.which("helm")

pytestmark = pytest.mark.skipif(HELM is None, reason="helm is not installed")

OIDC = {
    "secrets": {
        "database": {"existingSecret": "console-db"},
        "sessionKey": {"existingSecret": "console-session"},
        "oidcClientSecret": {"existingSecret": "console-oidc"},
    },
    "auth": {
        "publicUrl": "https://console.example.com",
        "oidc": {"issuer": "https://sso.example.com", "clientId": "console"},
    },
    "stores": {
        "stores": [
            {
                "name": "prod",
                "region": "us-east-1",
                "bucket": "b",
                "prefix": "terraform/{deployment}",
            }
        ]
    },
}


def merge(base, extra):
    out = dict(base)
    for key, value in extra.items():
        if value and isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge(out[key], value)
        else:
            out[key] = value
    return out


def helm(values, *args, name="t"):
    # through a values file, as an install reads it: numbers arrive as floats
    return subprocess.run(
        [HELM, "template", name, str(CHART), "-f", "-", *args],
        input=yaml.safe_dump(values),
        capture_output=True,
        text=True,
    )


def render(**extra):
    result = helm(merge(OIDC, extra))
    assert result.returncode == 0, result.stderr
    return {
        (doc["kind"], doc["metadata"]["name"]): doc
        for doc in yaml.safe_load_all(result.stdout)
        if doc
    }


def refused(values):
    result = helm(values)
    assert result.returncode != 0
    return result.stderr


def env(container):
    return {e["name"]: e.get("value", e.get("valueFrom")) for e in container["env"]}


def web(objects):
    deployment = objects[("Deployment", "t-tfworker-console")]
    return deployment["spec"]["template"]["spec"]


class TestWeb:
    def test_defaults(self):
        objects = render()
        pod = web(objects)
        (container,) = pod["containers"]
        values = env(container)
        assert container["args"] == ["serve"]
        assert values["TFWORKER_CONSOLE_AUTH"] == "oidc"
        assert values["TFWORKER_CONSOLE_AUTO_MIGRATE"] == "false"
        assert values["TFWORKER_CONSOLE_DATABASE_URL"] == {
            "secretKeyRef": {"name": "console-db", "key": "database-url"}
        }
        assert values["TFWORKER_CONSOLE_SECRET_KEY"]["secretKeyRef"]["name"] == (
            "console-session"
        )
        assert values["TFWORKER_CONSOLE_OIDC_CLIENT_SECRET"]["secretKeyRef"] == {
            "name": "console-oidc",
            "key": "client-secret",
        }
        assert values["TFWORKER_CONSOLE_OIDC_ISSUER"] == "https://sso.example.com"
        assert values["TFWORKER_CONSOLE_PUBLIC_URL"] == "https://console.example.com"
        assert (
            values["TFWORKER_CONSOLE_STORES_FILE"] == "/config/stores.yaml/stores.yaml"
        )
        assert "TFWORKER_CONSOLE_GROUPS_FILE" not in values
        assert container["livenessProbe"]["httpGet"]["path"] == "/livez"
        assert container["readinessProbe"]["httpGet"]["path"] == "/readyz"

    def test_large_numbers(self):
        objects = render(
            auth={"sessionMaxAge": 2592000},
            lockStaleAfter=2592000,
            reconcile={"mode": "inPod", "interval": 1000000},
            metrics={"mode": "port", "port": 19090},
        )
        values = env(web(objects)["containers"][0])
        # never 2.592e+06, which the console can't read as a number of seconds
        assert values["TFWORKER_CONSOLE_SESSION_MAX_AGE"] == "2592000"
        assert float(values["TFWORKER_CONSOLE_LOCK_STALE_AFTER"]) == 2592000
        assert float(values["TFWORKER_CONSOLE_RECONCILE_INTERVAL"]) == 1000000
        assert values["TFWORKER_CONSOLE_METRICS_PORT"] == "19090"

    def test_startup_probe(self):
        pod = web(render())
        (container,) = pod["containers"]
        startup = container["startupProbe"]
        assert startup["httpGet"]["path"] == "/livez"
        assert startup["periodSeconds"] * startup["failureThreshold"] >= 300
        assert pod["automountServiceAccountToken"] is False
        assert pod["terminationGracePeriodSeconds"] == 45

    def test_extra_env_and_volumes(self):
        objects = render(
            extraEnv=[{"name": "PGSSLMODE", "value": "verify-full"}],
            extraVolumes=[{"name": "ca", "configMap": {"name": "corp-ca"}}],
            extraVolumeMounts=[
                {"name": "ca", "mountPath": "/etc/ca", "readOnly": True}
            ],
        )
        cron = objects[("CronJob", "t-tfworker-console-reconcile")]
        job = objects[("Job", "t-tfworker-console-migrate")]["spec"]["template"]["spec"]
        for pod in (
            web(objects),
            cron["spec"]["jobTemplate"]["spec"]["template"]["spec"],
            job,
        ):
            (container,) = pod["containers"]
            assert env(container)["PGSSLMODE"] == "verify-full"
            assert "/etc/ca" in {m["mountPath"] for m in container["volumeMounts"]}
            assert "ca" in {v["name"] for v in pod["volumes"]}

    def test_image(self):
        (container,) = web(render())["containers"]
        assert container["image"] == "tfworker-console:0.0.0-dev"
        (container,) = web(render(image={"tag": "0.3.0"}))["containers"]
        assert container["image"] == "tfworker-console:0.3.0"
        pod = web(render(imagePullSecrets=[{"name": "registry"}]))
        assert pod["imagePullSecrets"] == [{"name": "registry"}]

    def test_roles_config_map(self):
        objects = render(auth={"rolesConfigMap": "console-roles"})
        pod = web(objects)
        volumes = {v["name"]: v for v in pod["volumes"]}
        assert volumes["roles"]["configMap"]["name"] == "console-roles"
        values = env(pod["containers"][0])
        assert values["TFWORKER_CONSOLE_ROLES_FILE"] == "/config/roles.yaml/roles.yaml"

    def test_hardened(self):
        pod = web(render())
        assert pod["securityContext"]["runAsNonRoot"] is True
        (container,) = pod["containers"]
        assert container["securityContext"]["readOnlyRootFilesystem"] is True
        assert container["securityContext"]["capabilities"]["drop"] == ["ALL"]
        mounts = {m["mountPath"] for m in container["volumeMounts"]}
        assert "/tmp" in mounts
        objects = render()
        cron = objects[("CronJob", "t-tfworker-console-reconcile")]
        job = objects[("Job", "t-tfworker-console-migrate")]["spec"]["template"]["spec"]
        for pod in (cron["spec"]["jobTemplate"]["spec"]["template"]["spec"], job):
            assert pod["securityContext"]["runAsNonRoot"] is True
            (container,) = pod["containers"]
            assert container["securityContext"]["readOnlyRootFilesystem"] is True

    def test_inline_config(self):
        objects = render(groups={"groups": [{"name": "Production"}]})
        data = objects[("ConfigMap", "t-tfworker-console-config")]["data"]
        assert yaml.safe_load(data["stores.yaml"])["stores"][0]["name"] == "prod"
        assert "groups.yaml" in data
        values = env(web(objects)["containers"][0])
        assert (
            values["TFWORKER_CONSOLE_GROUPS_FILE"] == "/config/groups.yaml/groups.yaml"
        )

    def test_existing_config_map(self):
        objects = render(stores={}, storesConfigMap="my-stores")
        assert ("ConfigMap", "t-tfworker-console-config") not in objects
        volumes = {v["name"]: v for v in web(objects)["volumes"]}
        assert volumes["stores"]["configMap"]["name"] == "my-stores"

    def test_config_changes_roll_the_pods(self):
        def checksum(objects):
            pod = objects[("Deployment", "t-tfworker-console")]["spec"]["template"]
            return pod["metadata"]["annotations"]["checksum/config"]

        other = {"stores": [{"name": "dev", "region": "us-east-1", "bucket": "d"}]}
        assert checksum(render()) != checksum(render(stores=other))

    def test_local_auth(self):
        objects = render(auth={"mode": "local"})
        values = env(web(objects)["containers"][0])
        assert values["TFWORKER_CONSOLE_AUTH"] == "local"
        assert not any(name.startswith("TFWORKER_CONSOLE_OIDC") for name in values)

    def test_ingress(self):
        objects = render(
            ingress={
                "enabled": True,
                "className": "nginx",
                "hosts": [{"host": "console.example.com"}],
            }
        )
        ingress = objects[("Ingress", "t-tfworker-console")]
        assert ingress["spec"]["ingressClassName"] == "nginx"
        (path,) = ingress["spec"]["rules"][0]["http"]["paths"]
        assert path["path"] == "/"
        assert path["backend"]["service"]["port"]["name"] == "http"

    def test_ingress_tls(self):
        tls = [{"hosts": ["console.example.com"], "secretName": "console-tls"}]
        objects = render(
            ingress={
                "enabled": True,
                "hosts": [{"host": "console.example.com"}],
                "tls": tls,
            }
        )
        assert objects[("Ingress", "t-tfworker-console")]["spec"]["tls"] == tls


class TestCredentials:
    def test_irsa(self):
        role = "arn:aws:iam::123456789012:role/console"
        objects = render(
            serviceAccount={"annotations": {"eks.amazonaws.com/role-arn": role}}
        )
        account = objects[("ServiceAccount", "t-tfworker-console")]
        assert account["metadata"]["annotations"]["eks.amazonaws.com/role-arn"] == role
        pod = web(objects)
        assert pod["serviceAccountName"] == "t-tfworker-console"
        assert "AWS_CONFIG_FILE" not in env(pod["containers"][0])
        assert "TFWORKER_CONSOLE_AWS_ROLE_ARN" not in env(pod["containers"][0])

    def test_base_role(self):
        role = "arn:aws:iam::123456789012:role/base"
        objects = render(awsRoleArn=role)
        for name, (_, template) in pods(objects).items():
            values = env(template["spec"]["containers"][0])
            assert values["TFWORKER_CONSOLE_AWS_ROLE_ARN"] == role, name

    def test_secrets_manager(self):
        objects = render(
            serviceAccount={"create": False, "name": "console"},
            database={"url": "mysql+pymysql://console@db/console"},
            secrets={
                "awsRegion": "eu-west-1",
                "database": {
                    "existingSecret": "",
                    "awsSecret": "console/db",
                    "key": "password",
                },
                "sessionKey": {"existingSecret": "", "awsSecret": "console/session"},
                "oidcClientSecret": {
                    "existingSecret": "",
                    "awsSecret": "console/oidc",
                    "key": "client_secret",
                },
            },
        )
        for name, (_, template) in pods(objects).items():
            values = env(template["spec"]["containers"][0])
            assert values["TFWORKER_CONSOLE_DATABASE_URL"] == (
                "mysql+pymysql://console@db/console"
            ), name
            assert values["TFWORKER_CONSOLE_DATABASE_PASSWORD_SECRET"] == "console/db"
            assert values["TFWORKER_CONSOLE_DATABASE_PASSWORD_FIELD"] == "password"
            assert values["TFWORKER_CONSOLE_SECRETS_REGION"] == "eu-west-1"
        values = env(web(objects)["containers"][0])
        assert values["TFWORKER_CONSOLE_SECRET_KEY_SECRET"] == "console/session"
        assert values["TFWORKER_CONSOLE_OIDC_CLIENT_SECRET_SECRET"] == "console/oidc"
        assert values["TFWORKER_CONSOLE_OIDC_CLIENT_SECRET_FIELD"] == "client_secret"
        assert "TFWORKER_CONSOLE_SECRET_KEY_FIELD" not in values
        assert "TFWORKER_CONSOLE_SECRET_KEY" not in values
        assert "TFWORKER_CONSOLE_OIDC_CLIENT_SECRET" not in values
        migrate = pods(objects)["migrate"][1]["spec"]
        assert migrate["serviceAccountName"] == "console"

    def test_existing_secret_keys(self):
        values = env(
            web(render(secrets={"sessionKey": {"key": "key"}}))["containers"][0]
        )
        assert values["TFWORKER_CONSOLE_SECRET_KEY"] == {
            "secretKeyRef": {"name": "console-session", "key": "key"}
        }
        assert values["TFWORKER_CONSOLE_DATABASE_URL"] == {
            "secretKeyRef": {"name": "console-db", "key": "database-url"}
        }

    def test_profiles_secret(self):
        objects = render(awsProfiles={"existingSecret": "aws-profiles"})
        pod = web(objects)
        values = env(pod["containers"][0])
        assert values["AWS_CONFIG_FILE"] == "/aws/config"
        assert values["AWS_SHARED_CREDENTIALS_FILE"] == "/aws/credentials"
        volumes = {v["name"]: v for v in pod["volumes"]}
        assert volumes["aws"]["secret"]["secretName"] == "aws-profiles"
        cron = objects[("CronJob", "t-tfworker-console-reconcile")]
        job = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        assert env(job["containers"][0])["AWS_CONFIG_FILE"] == "/aws/config"
        migrate = pods(objects)["migrate"][1]["spec"]
        assert env(migrate["containers"][0])["AWS_CONFIG_FILE"] == "/aws/config"
        assert {"name": "aws", "mountPath": "/aws", "readOnly": True} in migrate[
            "containers"
        ][0]["volumeMounts"]
        volumes = {v["name"]: v for v in migrate["volumes"]}
        assert volumes["aws"]["secret"]["secretName"] == "aws-profiles"


class TestReconcile:
    def test_cron_job(self):
        objects = render()
        values = env(web(objects)["containers"][0])
        assert values["TFWORKER_CONSOLE_RECONCILE_INTERVAL"] == "0"
        cron = objects[("CronJob", "t-tfworker-console-reconcile")]
        assert cron["spec"]["concurrencyPolicy"] == "Forbid"
        assert cron["spec"]["startingDeadlineSeconds"] == 300
        assert cron["spec"]["jobTemplate"]["spec"]["activeDeadlineSeconds"] == 1800
        job = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        (container,) = job["containers"]
        assert container["args"] == ["reconcile"]
        assert "TFWORKER_CONSOLE_STORES_FILE" in env(container)

    def test_long_release_names(self):
        result = helm(OIDC, name="a" * 53)
        assert result.returncode == 0, result.stderr
        for doc in yaml.safe_load_all(result.stdout):
            if doc and doc["kind"] == "CronJob":
                # Kubernetes limits CronJob names to 52 characters
                assert len(doc["metadata"]["name"]) <= 52

    def test_in_pod(self):
        objects = render(reconcile={"mode": "inPod", "interval": 120})
        assert not any(kind == "CronJob" for kind, _ in objects)
        values = env(web(objects)["containers"][0])
        assert values["TFWORKER_CONSOLE_RECONCILE_INTERVAL"] == "120"


class TestMigrations:
    def test_hook(self):
        job = render()[("Job", "t-tfworker-console-migrate")]
        hooks = job["metadata"]["annotations"]["helm.sh/hook"]
        assert hooks == "pre-install,pre-upgrade"
        spec = job["spec"]["template"]["spec"]
        (container,) = spec["containers"]
        assert container["args"] == ["db", "upgrade"]
        # the chart's service account isn't there yet on a first install
        assert "serviceAccountName" not in spec
        assert list(env(container)) == ["TFWORKER_CONSOLE_DATABASE_URL"]
        assert spec["automountServiceAccountToken"] is False

    def test_existing_service_account(self):
        objects = render(serviceAccount={"create": False, "name": "console"})
        assert ("ServiceAccount", "t-tfworker-console") not in objects
        job = objects[("Job", "t-tfworker-console-migrate")]["spec"]["template"]["spec"]
        assert job["serviceAccountName"] == "console"
        assert web(objects)["serviceAccountName"] == "console"

    def test_annotations(self):
        annotations = {
            "argocd.argoproj.io/hook": "Sync",
            "argocd.argoproj.io/sync-wave": "-1",
        }
        objects = render(
            database={"url": "mysql+pymysql://console@db/console"},
            secrets={"database": {"existingSecret": "", "awsSecret": "console/db"}},
            migrations={"annotations": annotations},
        )
        job = objects[("Job", "t-tfworker-console-migrate")]
        assert job["metadata"]["annotations"] == annotations
        spec = job["spec"]["template"]["spec"]
        assert spec["serviceAccountName"] == "t-tfworker-console"

    def test_off(self):
        objects = render(migrations={"enabled": False})
        assert ("Job", "t-tfworker-console-migrate") not in objects


class TestEvents:
    def test_events(self):
        queue = "https://sqs.us-east-1.amazonaws.com/123456789012/runs"
        objects = render(
            events={"enabled": True, "queueUrl": queue, "region": "us-east-1"}
        )
        values = env(web(objects)["containers"][0])
        assert values["TFWORKER_CONSOLE_EVENTS_QUEUE_URL"] == queue
        assert values["TFWORKER_CONSOLE_EVENTS_REGION"] == "us-east-1"
        assert "TFWORKER_CONSOLE_EVENTS_ROLE_ARN" not in values


class TestMetrics:
    def test_off(self):
        objects = render()
        values = env(web(objects)["containers"][0])
        assert values["TFWORKER_CONSOLE_METRICS"] == "off"
        assert not any(kind == "ServiceMonitor" for kind, _ in objects)

    def test_unquoted_off(self):
        objects = render(metrics={"mode": False})
        assert env(web(objects)["containers"][0])["TFWORKER_CONSOLE_METRICS"] == "off"

    def test_port(self):
        objects = render(metrics={"mode": "port"}, service={"type": "LoadBalancer"})
        pod = objects[("Deployment", "t-tfworker-console")]["spec"]["template"]
        (container,) = pod["spec"]["containers"]
        assert {"name": "metrics", "containerPort": 9090} in container["ports"]
        assert pod["metadata"]["annotations"]["prometheus.io/port"] == "9090"
        # the unauthenticated port stays off the console's own Service
        ports = objects[("Service", "t-tfworker-console")]["spec"]["ports"]
        assert [p["name"] for p in ports] == ["http"]
        service = objects[("Service", "t-tfworker-console-metrics")]["spec"]
        assert service["type"] == "ClusterIP"
        assert [p["port"] for p in service["ports"]] == [9090]

    def test_port_with_a_service_monitor(self):
        objects = render(metrics={"mode": "port", "serviceMonitor": {"enabled": True}})
        pod = objects[("Deployment", "t-tfworker-console")]["spec"]["template"]
        # the ServiceMonitor scrapes; annotations would make some setups scrape twice
        assert "prometheus.io/port" not in pod["metadata"]["annotations"]
        monitor = objects[("ServiceMonitor", "t-tfworker-console")]
        selector = monitor["spec"]["selector"]["matchLabels"]
        assert selector["app.kubernetes.io/component"] == "metrics"
        metrics = objects[("Service", "t-tfworker-console-metrics")]["metadata"]
        assert metrics["labels"]["app.kubernetes.io/component"] == "metrics"
        (endpoint,) = monitor["spec"]["endpoints"]
        assert endpoint["port"] == "metrics"
        assert "authorization" not in endpoint

    def test_token(self):
        objects = render(
            metrics={
                "mode": "token",
                "serviceMonitor": {
                    "enabled": True,
                    "tokenSecret": {"name": "console-metrics"},
                },
            }
        )
        ports = objects[("Service", "t-tfworker-console")]["spec"]["ports"]
        assert [p["name"] for p in ports] == ["http"]
        assert ("Service", "t-tfworker-console-metrics") not in objects
        monitor = objects[("ServiceMonitor", "t-tfworker-console")]
        selector = monitor["spec"]["selector"]["matchLabels"]
        assert selector["app.kubernetes.io/component"] == "web"
        (endpoint,) = objects[("ServiceMonitor", "t-tfworker-console")]["spec"][
            "endpoints"
        ]
        assert endpoint["port"] == "http"
        assert endpoint["authorization"]["credentials"] == {
            "name": "console-metrics",
            "key": "token",
        }


def pods(objects):
    deployment = objects[("Deployment", "t-tfworker-console")]
    cronjob = objects[("CronJob", "t-tfworker-console-reconcile")]
    job = objects[("Job", "t-tfworker-console-migrate")]
    return {
        "web": (deployment, deployment["spec"]["template"]),
        "reconcile": (cronjob, cronjob["spec"]["jobTemplate"]["spec"]["template"]),
        "migrate": (job, job["spec"]["template"]),
    }


def check(pod):
    annotation = pod["metadata"]["annotations"]["ad.datadoghq.com/console.checks"]
    (instance,) = json.loads(annotation)["openmetrics"]["instances"]
    return instance


class TestDatadog:
    def test_off(self):
        for workload, pod in pods(render(podAnnotations={"a": "b"})).values():
            for labels in (workload["metadata"]["labels"], pod["metadata"]["labels"]):
                assert not any("datadoghq" in key for key in labels)
            annotations = dict(pod["metadata"]["annotations"])
            annotations.pop("checksum/config", None)
            assert annotations == {"a": "b"}

    def test_unified_service_tags(self):
        objects = render(
            image={"tag": "1.4.0+abc"},
            podAnnotations={"a": "b"},
            datadog={
                "enabled": True,
                "env": "prod",
                "tags": ["team:platform", "url:https://x.example.com"],
            },
        )
        for workload, pod in pods(objects).values():
            for labels in (workload["metadata"]["labels"], pod["metadata"]["labels"]):
                assert labels["tags.datadoghq.com/env"] == "prod"
                assert labels["tags.datadoghq.com/service"] == "tfworker-console"
                assert labels["tags.datadoghq.com/version"] == "1.4.0_abc"
            annotations = pod["metadata"]["annotations"]
            assert json.loads(annotations["ad.datadoghq.com/tags"]) == {
                "team": "platform",
                "url": "https://x.example.com",
            }
            assert annotations["a"] == "b"
            assert "ad.datadoghq.com/console.checks" not in annotations

    def test_defaults_and_overrides(self):
        objects = render(datadog={"enabled": True})
        _, pod = pods(objects)["web"]
        labels = pod["metadata"]["labels"]
        assert "tags.datadoghq.com/env" not in labels
        assert labels["tags.datadoghq.com/version"] == "0.0.0-dev"
        assert "ad.datadoghq.com/tags" not in pod["metadata"]["annotations"]
        _, job = pods(objects)["migrate"]
        assert "annotations" not in job["metadata"]

        objects = render(
            datadog={"enabled": True, "service": "console", "version": "2"}
        )
        _, pod = pods(objects)["reconcile"]
        assert pod["metadata"]["labels"]["tags.datadoghq.com/service"] == "console"
        assert pod["metadata"]["labels"]["tags.datadoghq.com/version"] == "2"

    def test_scrape_in_port_mode(self):
        objects = render(
            metrics={"mode": "port", "port": 19090},
            datadog={
                "enabled": True,
                "metrics": {
                    "enabled": True,
                    "extraConfig": {"min_collection_interval": 60},
                },
            },
        )
        _, pod = pods(objects)["web"]
        assert check(pod) == {
            "openmetrics_endpoint": "http://%%host%%:19090/metrics",
            "namespace": "tfworker",
            "metrics": ["tfworker_console_.*"],
            "min_collection_interval": 60,
        }
        # the Agent's Prometheus autodiscovery would scrape them a second time
        assert "prometheus.io/scrape" not in pod["metadata"]["annotations"]
        for name in ("reconcile", "migrate"):
            _, other = pods(objects)[name]
            assert "ad.datadoghq.com/console.checks" not in other["metadata"].get(
                "annotations", {}
            )

    def test_repeated_tag_keys_keep_every_value(self):
        objects = render(
            datadog={"enabled": True, "tags": ["team:a", "team:b", "tier:web"]}
        )
        _, pod = pods(objects)["web"]
        tags = json.loads(pod["metadata"]["annotations"]["ad.datadoghq.com/tags"])
        assert tags == {"team": ["a", "b"], "tier": "web"}

    def test_pod_annotations_win(self):
        objects = render(
            metrics={"mode": "port"},
            podAnnotations={
                "ad.datadoghq.com/tags": "{}",
                "ad.datadoghq.com/console.checks": "{}",
            },
            datadog={
                "enabled": True,
                "tags": ["team:a"],
                "metrics": {"enabled": True, "extraConfig": None},
            },
        )
        for _, pod in pods(objects).values():
            annotations = pod["metadata"]["annotations"]
            assert annotations["ad.datadoghq.com/tags"] == "{}"
        _, pod = pods(objects)["web"]
        assert pod["metadata"]["annotations"]["ad.datadoghq.com/console.checks"] == "{}"

    def test_scrape_in_token_mode(self):
        result = helm(
            merge(
                OIDC,
                {
                    "metrics": {"mode": "token"},
                    "datadog": {
                        "enabled": True,
                        "metrics": {
                            "enabled": True,
                            "authorizationSecret": {"name": "console-metrics"},
                        },
                    },
                },
            ),
            "--namespace",
            "tools",
        )
        assert result.returncode == 0, result.stderr
        (deployment,) = [
            doc
            for doc in yaml.safe_load_all(result.stdout)
            if doc and doc["kind"] == "Deployment"
        ]
        instance = check(deployment["spec"]["template"])
        assert instance["openmetrics_endpoint"] == "http://%%host%%:8000/metrics"
        assert instance["headers"] == {
            "Authorization": "ENC[k8s_secret@tools/console-metrics/authorization]"
        }


class TestRefused:
    @pytest.mark.parametrize(
        "values, message",
        [
            (
                {"secrets": {"database": {"existingSecret": ""}}},
                "set one of secrets.database.existingSecret",
            ),
            (
                {"database": {"url": "mysql://db/c"}},
                "secrets.database.awsSecret and database.url go together",
            ),
            (
                {"secrets": {"database": {"existingSecret": "", "awsSecret": "db"}}},
                "secrets.database.awsSecret and database.url go together",
            ),
            (
                {
                    "database": {"url": "mysql://db/c"},
                    "secrets": {"database": {"existingSecret": "", "awsSecret": "db"}},
                },
                "set migrations.annotations to run the Job after it",
            ),
            (
                {"secrets": {"database": {"awsSecret": "db"}}},
                "secrets.database.existingSecret or secrets.database.awsSecret, not both",
            ),
            (
                {"secrets": {"sessionKey": {"awsSecret": "s"}}},
                "secrets.sessionKey.existingSecret or secrets.sessionKey.awsSecret, not both",
            ),
            (
                {"secrets": {"oidcClientSecret": {"awsSecret": "s"}}},
                "not both",
            ),
            ({"auth": {"mode": "none"}}, "auth.allowNone"),
            ({"auth": {"mode": "magic"}}, "auth.mode must be"),
            ({"secrets": {"sessionKey": {"existingSecret": ""}}}, "sessionKey"),
            ({"auth": {"publicUrl": ""}}, "auth.publicUrl"),
            ({"auth": {"oidc": {"issuer": ""}}}, "auth.oidc.issuer"),
            ({"reconcile": {"mode": "sometimes"}}, "reconcile.mode"),
            ({"metrics": {"mode": "always"}}, "metrics.mode"),
            ({"events": {"enabled": True}}, "events.queueUrl"),
            (
                {"events": {"enabled": True, "queueUrl": "q"}, "stores": {}},
                "events need the stores",
            ),
            ({"storesConfigMap": "mine"}, "set stores inline or name its ConfigMap"),
            ({"ingress": {"enabled": True}}, "ingress.hosts"),
            (
                {"metrics": {"serviceMonitor": {"enabled": True}}},
                "metrics.mode token or port",
            ),
            (
                {"metrics": {"mode": "token", "serviceMonitor": {"enabled": True}}},
                "tokenSecret.name",
            ),
            (
                {
                    "metrics": {"mode": "port"},
                    "datadog": {"metrics": {"enabled": True}},
                },
                "datadog.metrics needs datadog.enabled",
            ),
            (
                {"datadog": {"enabled": True, "metrics": {"enabled": True}}},
                "datadog.metrics needs metrics.mode token or port",
            ),
            (
                {
                    "metrics": {"mode": "token"},
                    "datadog": {"enabled": True, "metrics": {"enabled": True}},
                },
                "datadog.metrics.authorizationSecret",
            ),
            (
                {"datadog": {"enabled": True, "tags": ["platform"]}},
                "datadog.tags entries are key:value",
            ),
            (
                {"datadog": {"enabled": True, "tags": [":x"]}},
                "datadog.tags entries are key:value",
            ),
            (
                {"datadog": {"enabled": True, "tags": ["empty:"]}},
                "datadog.tags entries are key:value",
            ),
            (
                {"datadog": {"enabled": True, "tags": [{"team": "platform"}]}},
                "strings",
            ),
            (
                {"datadog": {"enabled": True}, "image": {"tag": "1.2@sha256:ab"}},
                "datadog.version",
            ),
            (
                {"datadog": {"enabled": True, "env": "prod/eu"}},
                "datadog.env",
            ),
            (
                {
                    "metrics": {"mode": "port"},
                    "datadog": {
                        "enabled": True,
                        "metrics": {"enabled": True, "metrics": []},
                    },
                },
                "at least one metrics entry",
            ),
        ],
    )
    def test_refused(self, values, message):
        assert message in refused(merge(OIDC, values))

    def test_auth_none_for_development(self):
        objects = render(auth={"mode": "none", "allowNone": True})
        values = env(web(objects)["containers"][0])
        assert values["TFWORKER_CONSOLE_AUTH"] == "none"
        assert values["TFWORKER_CONSOLE_AUTH_ALLOW_REMOTE_NONE"] == "true"
        assert "TFWORKER_CONSOLE_SECRET_KEY" not in values


def test_lint():
    result = subprocess.run(
        [HELM, "lint", str(CHART), "-f", "-"],
        input=yaml.safe_dump(OIDC),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
