{{- define "console.name" -}}
{{- .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "console.fullname" -}}
{{- if contains .Chart.Name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "console.selectorLabels" -}}
app.kubernetes.io/name: {{ include "console.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "console.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{ include "console.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "console.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "console.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{- define "console.image" -}}
{{- printf "%s:%s" .Values.image.repository (default .Chart.AppVersion .Values.image.tag) -}}
{{- end -}}

{{- /* secrets.<name> as JSON, with an existingSecret's default key filled in. */ -}}
{{- define "console.secret" -}}
{{- $root := index . 0 -}}
{{- $name := index . 1 -}}
{{- $secret := index $root.Values.secrets $name -}}
{{- if and $secret.existingSecret $secret.awsSecret -}}
{{- fail (printf "set secrets.%s.existingSecret or secrets.%s.awsSecret, not both" $name $name) -}}
{{- end -}}
{{- $key := $secret.key -}}
{{- if $secret.existingSecret -}}
{{- $key = $key | default (get (dict "database" "database-url" "sessionKey" "secret-key" "oidcClientSecret" "client-secret") $name) -}}
{{- end -}}
{{- dict "existingSecret" $secret.existingSecret "awsSecret" $secret.awsSecret "key" $key | toJson -}}
{{- end -}}

{{- /* A secret's env: the value from a Kubernetes Secret, or the Secrets Manager secret and field to read it from. */ -}}
{{- define "console.secretEnv" -}}
{{- $secret := include "console.secret" (list (index . 0) (index . 1)) | fromJson -}}
{{- $variable := index . 2 -}}
{{- if $secret.existingSecret }}
- name: TFWORKER_CONSOLE_{{ $variable }}
  valueFrom:
    secretKeyRef:
      name: {{ $secret.existingSecret }}
      key: {{ $secret.key }}
{{- else if $secret.awsSecret }}
- name: TFWORKER_CONSOLE_{{ $variable }}_SECRET
  value: {{ $secret.awsSecret | quote }}
{{- with $secret.key }}
- name: TFWORKER_CONSOLE_{{ $variable }}_FIELD
  value: {{ . | quote }}
{{- end }}
{{- end }}
{{- end -}}

{{/* Refuse settings the console would refuse, before anything is installed. */}}
{{- define "console.validate" -}}
{{- $database := include "console.secret" (list . "database") | fromJson -}}
{{- if ne (empty $database.awsSecret) (empty .Values.database.url) -}}
{{- fail "secrets.database.awsSecret and database.url go together: the URL without its password, and the secret holding it; put a whole URL in a Kubernetes Secret (secrets.database.existingSecret)" -}}
{{- end -}}
{{- if and $database.awsSecret .Values.serviceAccount.create .Values.migrations.enabled (not .Values.migrations.annotations) -}}
{{- fail "with secrets.database.awsSecret the migration Job reads the password as the chart's service account, which a pre-install hook runs before: create it beforehand and set serviceAccount.create=false, set migrations.annotations to run the Job after it, or migrations.enabled=false" -}}
{{- end -}}
{{- if eq (empty $database.existingSecret) (empty $database.awsSecret) -}}
{{- fail "set one of secrets.database.existingSecret (a Secret holding the database URL) or secrets.database.awsSecret" -}}
{{- end -}}
{{- $mode := .Values.auth.mode -}}
{{- if not (has $mode (list "oidc" "local" "none")) -}}
{{- fail (printf "auth.mode must be oidc, local or none, not %s" $mode) -}}
{{- end -}}
{{- if and (eq $mode "none") (not .Values.auth.allowNone) -}}
{{- fail "auth.mode none lets everyone who reaches the console act as an admin; set auth.allowNone=true for a development install" -}}
{{- end -}}
{{- $sessionKey := include "console.secret" (list . "sessionKey") | fromJson -}}
{{- if and (ne $mode "none") (not (or $sessionKey.existingSecret $sessionKey.awsSecret)) -}}
{{- fail "set secrets.sessionKey.existingSecret or secrets.sessionKey.awsSecret to sign session cookies" -}}
{{- end -}}
{{- $_ := include "console.secret" (list . "oidcClientSecret") -}}
{{- if eq $mode "oidc" -}}
{{- if not .Values.auth.publicUrl -}}
{{- fail "auth.publicUrl is required with oidc, for the redirect" -}}
{{- end -}}
{{- if or (not .Values.auth.oidc.issuer) (not .Values.auth.oidc.clientId) -}}
{{- fail "auth.oidc.issuer and auth.oidc.clientId are required with oidc" -}}
{{- end -}}
{{- end -}}
{{- if not (has .Values.reconcile.mode (list "inPod" "cronJob")) -}}
{{- fail "reconcile.mode must be inPod or cronJob" -}}
{{- end -}}
{{- if not (has (include "console.metricsMode" .) (list "off" "token" "port")) -}}
{{- fail "metrics.mode must be off, token or port" -}}
{{- end -}}
{{- if and .Values.events.enabled (not .Values.events.queueUrl) -}}
{{- fail "events.queueUrl is required when events are enabled" -}}
{{- end -}}
{{- if and .Values.events.enabled (not (or .Values.stores .Values.storesConfigMap)) -}}
{{- fail "events need the stores they come from: set stores or storesConfigMap" -}}
{{- end -}}
{{- range $pair := list (list "stores" .Values.stores .Values.storesConfigMap) (list "groups" .Values.groups .Values.groupsConfigMap) (list "auth.roles" .Values.auth.roles .Values.auth.rolesConfigMap) -}}
{{- if and (index $pair 1) (index $pair 2) -}}
{{- fail (printf "set %s inline or name its ConfigMap, not both" (index $pair 0)) -}}
{{- end -}}
{{- end -}}
{{- if and .Values.ingress.enabled (not .Values.ingress.hosts) -}}
{{- fail "ingress.hosts needs at least one host when the ingress is enabled" -}}
{{- end -}}

{{- if and .Values.metrics.serviceMonitor.enabled (eq (include "console.metricsMode" .) "off") -}}
{{- fail "metrics.serviceMonitor needs metrics.mode token or port" -}}
{{- end -}}
{{- if and .Values.metrics.serviceMonitor.enabled (eq (include "console.metricsMode" .) "token") (not .Values.metrics.serviceMonitor.tokenSecret.name) -}}
{{- fail "metrics.serviceMonitor.tokenSecret.name is required in token mode" -}}
{{- end -}}
{{- if and .Values.datadog.metrics.enabled (not .Values.datadog.enabled) -}}
{{- fail "datadog.metrics needs datadog.enabled" -}}
{{- end -}}
{{- if and .Values.datadog.metrics.enabled (eq (include "console.metricsMode" .) "off") -}}
{{- fail "datadog.metrics needs metrics.mode token or port" -}}
{{- end -}}
{{- if and .Values.datadog.metrics.enabled (eq (include "console.metricsMode" .) "token") (not (and .Values.datadog.metrics.authorizationSecret.name .Values.datadog.metrics.authorizationSecret.key)) -}}
{{- fail "datadog.metrics.authorizationSecret name and key are required in token mode" -}}
{{- end -}}
{{- if and .Values.datadog.metrics.enabled (not (and .Values.datadog.metrics.namespace .Values.datadog.metrics.metrics)) -}}
{{- fail "datadog.metrics needs a namespace and at least one metrics entry" -}}
{{- end -}}
{{- if .Values.datadog.enabled -}}
{{- $_ := include "console.datadogTags" . -}}
{{- range $name, $value := include "console.datadogTagLabels" . | fromJson -}}
{{- if or (gt (len $value) 63) (not (regexMatch "^([A-Za-z0-9]([-A-Za-z0-9_.]*[A-Za-z0-9])?)?$" $value)) -}}
{{- fail (printf "datadog.%s %q is not a valid Kubernetes label value: at most 63 letters, digits, '-', '_' or '.', starting and ending with a letter or digit" $name $value) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "console.configMapName" -}}
{{- include "console.fullname" . -}}-config
{{- end -}}

{{/* The config files and where each comes from: [file, inline values, existing ConfigMap]. */}}
{{- define "console.files" -}}
{{- $files := list -}}
{{- if or .Values.stores .Values.storesConfigMap -}}
{{- $files = append $files (list "stores.yaml" .Values.storesConfigMap "STORES_FILE") -}}
{{- end -}}
{{- if or .Values.groups .Values.groupsConfigMap -}}
{{- $files = append $files (list "groups.yaml" .Values.groupsConfigMap "GROUPS_FILE") -}}
{{- end -}}
{{- if or .Values.auth.roles .Values.auth.rolesConfigMap -}}
{{- $files = append $files (list "roles.yaml" .Values.auth.rolesConfigMap "ROLES_FILE") -}}
{{- end -}}
{{- toJson $files -}}
{{- end -}}

{{/* Settings every console container shares: the web app, the CronJob and the migration Job. */}}
{{- define "console.databaseEnv" -}}
{{- $database := include "console.secret" (list . "database") | fromJson -}}
{{- if $database.existingSecret }}
{{- include "console.secretEnv" (list . "database" "DATABASE_URL") }}
{{- else }}
- name: TFWORKER_CONSOLE_DATABASE_URL
  value: {{ .Values.database.url | quote }}
{{- include "console.secretEnv" (list . "database" "DATABASE_PASSWORD") }}
{{- end }}
{{- with .Values.secrets.awsRegion }}
- name: TFWORKER_CONSOLE_SECRETS_REGION
  value: {{ . | quote }}
{{- end }}
{{- end -}}

{{- define "console.awsEnv" -}}
{{- with .Values.awsRoleArn }}
- name: TFWORKER_CONSOLE_AWS_ROLE_ARN
  value: {{ . | quote }}
{{- end }}
{{- if .Values.awsProfiles.existingSecret }}
- name: AWS_CONFIG_FILE
  value: /aws/config
- name: AWS_SHARED_CREDENTIALS_FILE
  value: /aws/credentials
{{- end }}
{{- end -}}

{{- define "console.awsVolume" -}}
{{- if .Values.awsProfiles.existingSecret }}
- name: aws
  secret:
    secretName: {{ .Values.awsProfiles.existingSecret }}
    items:
      - key: {{ .Values.awsProfiles.configKey }}
        path: config
      - key: {{ .Values.awsProfiles.credentialsKey }}
        path: credentials
{{- end }}
{{- end -}}

{{- define "console.awsVolumeMount" -}}
{{- if .Values.awsProfiles.existingSecret }}
- name: aws
  mountPath: /aws
  readOnly: true
{{- end }}
{{- end -}}

{{- define "console.commonEnv" -}}
{{ include "console.databaseEnv" . }}
{{- range (include "console.files" . | fromJsonArray) }}
- name: TFWORKER_CONSOLE_{{ index . 2 }}
  value: /config/{{ index . 0 }}/{{ index . 0 }}
{{- end }}
{{- include "console.awsEnv" . }}
{{- with .Values.extraEnv }}
{{ toYaml . }}
{{- end }}
{{- end -}}

{{- define "console.volumes" -}}
- name: tmp
  emptyDir:
    sizeLimit: {{ .Values.tmpSizeLimit }}
{{- range (include "console.files" . | fromJsonArray) }}
- name: {{ index . 0 | replace ".yaml" "" }}
  configMap:
    name: {{ default (include "console.configMapName" $) (index . 1) }}
    items:
      - key: {{ index . 0 }}
        path: {{ index . 0 }}
{{- end }}
{{- include "console.awsVolume" . }}
{{- with .Values.extraVolumes }}
{{ toYaml . }}
{{- end }}
{{- end -}}

{{- define "console.volumeMounts" -}}
- name: tmp
  mountPath: /tmp
{{- range (include "console.files" . | fromJsonArray) }}
- name: {{ index . 0 | replace ".yaml" "" }}
  mountPath: /config/{{ index . 0 }}
  readOnly: true
{{- end }}
{{- include "console.awsVolumeMount" . }}
{{- with .Values.extraVolumeMounts }}
{{ toYaml . }}
{{- end }}
{{- end -}}

{{- define "console.podSpecCommon" -}}
{{- with .Values.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
securityContext:
  {{- toYaml .Values.podSecurityContext | nindent 2 }}
{{- with .Values.nodeSelector }}
nodeSelector:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.tolerations }}
tolerations:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.affinity }}
affinity:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end -}}

{{/* metrics.mode, where an unquoted off reads as false in YAML */}}
{{- define "console.metricsMode" -}}
{{- $mode := .Values.metrics.mode -}}
{{- if eq (toString $mode) "false" -}}off{{- else -}}{{ toString $mode }}{{- end -}}
{{- end -}}

{{/* Unified service tags, for the workloads and their pods. */}}
{{- define "console.datadogLabels" -}}
{{- if .Values.datadog.enabled -}}
{{- range $name, $value := include "console.datadogTagLabels" . | fromJson }}
tags.datadoghq.com/{{ $name }}: {{ $value | quote }}
{{- end }}
{{- end -}}
{{- end -}}

{{- define "console.datadogTagLabels" -}}
{{- $labels := dict "service" (toString (default (include "console.name" .) .Values.datadog.service)) -}}
{{- $_ := set $labels "version" (.Values.datadog.version | default .Values.image.tag | default .Chart.AppVersion | toString | replace "+" "_") -}}
{{- with .Values.datadog.env -}}
{{- $_ := set $labels "env" (toString .) -}}
{{- end -}}
{{- toJson $labels -}}
{{- end -}}

{{/* datadog.tags as the JSON map the ad.datadoghq.com/tags annotation takes; a repeated key gets a list. */}}
{{- define "console.datadogTags" -}}
{{- $tags := dict -}}
{{- range .Values.datadog.tags -}}
{{- if not (kindIs "string" .) -}}
{{- fail (printf "datadog.tags entries are \"key:value\" strings, not %v" .) -}}
{{- end -}}
{{- $parts := splitn ":" 2 . -}}
{{- if or (not (contains ":" .)) (not $parts._0) (not $parts._1) -}}
{{- fail (printf "datadog.tags entries are key:value, not %s" .) -}}
{{- end -}}
{{- $_ := set $tags $parts._0 (append (get $tags $parts._0 | default list) $parts._1) -}}
{{- end -}}
{{- range $key, $values := $tags -}}
{{- if eq (len $values) 1 -}}
{{- $_ := set $tags $key (first $values) -}}
{{- end -}}
{{- end -}}
{{- toJson $tags -}}
{{- end -}}

{{/* Pod annotations every console pod gets from datadog, unless podAnnotations sets them. */}}
{{- define "console.datadogPodAnnotations" -}}
{{- if and .Values.datadog.enabled .Values.datadog.tags (not (hasKey (.Values.podAnnotations | default dict) "ad.datadoghq.com/tags")) -}}
ad.datadoghq.com/tags: {{ include "console.datadogTags" . | quote }}
{{- end -}}
{{- end -}}

{{/* The Agent's openmetrics check on the web container, as an Autodiscovery annotation. */}}
{{- define "console.datadogCheck" -}}
{{- if not (hasKey (.Values.podAnnotations | default dict) "ad.datadoghq.com/console.checks") -}}
{{- $dd := .Values.datadog.metrics -}}
{{- $instance := dict "namespace" $dd.namespace "metrics" $dd.metrics -}}
{{- if eq (include "console.metricsMode" .) "port" -}}
{{- $_ := set $instance "openmetrics_endpoint" (printf "http://%%%%host%%%%:%d/metrics" (int64 .Values.metrics.port)) -}}
{{- else -}}
{{- $_ := set $instance "openmetrics_endpoint" "http://%%host%%:8000/metrics" -}}
{{- $secret := printf "ENC[k8s_secret@%s/%s/%s]" .Release.Namespace $dd.authorizationSecret.name $dd.authorizationSecret.key -}}
{{- $_ := set $instance "headers" (dict "Authorization" $secret) -}}
{{- end -}}
{{- $instance = mergeOverwrite $instance (deepCopy ($dd.extraConfig | default dict)) -}}
{{- $check := dict "openmetrics" (dict "init_config" (dict) "instances" (list $instance)) -}}
ad.datadoghq.com/console.checks: {{ toJson $check | quote }}
{{- end -}}
{{- end -}}

{{/* Annotations for the CronJob's and migration Job's pods. */}}
{{- define "console.podAnnotations" -}}
{{- include "console.datadogPodAnnotations" . -}}
{{- with .Values.podAnnotations }}
{{ toYaml . }}
{{- end -}}
{{- end -}}
