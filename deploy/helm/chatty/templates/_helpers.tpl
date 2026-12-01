{{/*
Expand the name of the chart.
*/}}
{{- define "chatty.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
*/}}
{{- define "chatty.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "chatty.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels.
*/}}
{{- define "chatty.labels" -}}
helm.sh/chart: {{ include "chatty.chart" . }}
app.kubernetes.io/name: {{ include "chatty.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Component selector labels.
Usage: {{ include "chatty.componentSelectorLabels" (dict "context" . "component" "api") }}
*/}}
{{- define "chatty.componentSelectorLabels" -}}
app.kubernetes.io/name: {{ include "chatty.name" .context }}
app.kubernetes.io/instance: {{ .context.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end }}

{{/*
Secret name (external or chart-managed).
*/}}
{{- define "chatty.secretName" -}}
{{- if .Values.secrets.existingSecret }}
{{- .Values.secrets.existingSecret }}
{{- else }}
{{- printf "%s-secrets" (include "chatty.fullname" .) }}
{{- end }}
{{- end }}

{{/*
ConfigMap name.
*/}}
{{- define "chatty.configMapName" -}}
{{- printf "%s-config" (include "chatty.fullname" .) }}
{{- end }}

{{/*
ServiceAccount name.
*/}}
{{- define "chatty.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "chatty.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
API image tag helper.
*/}}
{{- define "chatty.apiImage" -}}
{{- $tag := default .Chart.AppVersion .Values.api.image.tag -}}
{{- printf "%s:%s" .Values.api.image.repository $tag -}}
{{- end }}

{{/*
Frontend image tag helper.
*/}}
{{- define "chatty.frontendImage" -}}
{{- $tag := default .Chart.AppVersion .Values.frontend.image.tag -}}
{{- printf "%s:%s" .Values.frontend.image.repository $tag -}}
{{- end }}

{{/*
Voice worker image tag helper.
*/}}
{{- define "chatty.voiceWorkerImage" -}}
{{- $tag := default .Chart.AppVersion .Values.voiceWorker.image.tag -}}
{{- printf "%s:%s" .Values.voiceWorker.image.repository $tag -}}
{{- end }}
