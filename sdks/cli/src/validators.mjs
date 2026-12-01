/**
 * Local schema validators for Chatty starter templates (`templates/*.json`)
 * and versioned plugin manifests (`chatty-plugin.json`, schema v1.0).
 */

const TEMPLATE_ID_RE = /^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$/;
const HEX_COLOR_RE = /^#[0-9a-fA-F]{6}$/;

const PLUGIN_ID_RE = /^[a-z0-9][a-z0-9._-]{1,62}[a-z0-9]$/;
const CHANNEL_SLUG_RE = /^[a-z0-9][a-z0-9_-]{1,46}[a-z0-9]$/;
const TOOL_NAME_RE = /^[a-zA-Z][a-zA-Z0-9_-]{0,63}$/;
const SEMVER_RE =
  /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$/;

export const ALLOWED_PLUGIN_SCOPES = new Set([
  "messages:read",
  "messages:write",
  "rag:read",
  "rag:write",
  "tools:invoke",
  "channels:send",
  "channels:receive",
  "handoff:read",
  "handoff:write",
  "leads:read",
  "leads:write",
  "kb:query",
]);

export const LIFECYCLE_HOOK_EVENTS = new Set([
  "before_incoming_message",
  "after_rag_retrieval",
  "before_outgoing_message",
  "on_handoff",
]);

const ALLOWED_PLUGIN_TOP_KEYS = new Set([
  "schema_version",
  "id",
  "version",
  "name",
  "description",
  "runtime",
  "endpoint_url",
  "scopes",
  "credentials_schema",
  "tools",
  "hooks",
  "channels",
  "external_kb",
]);

const ALLOWED_CAMPAIGN_TYPES = new Set(["chat_bubble", "popup_modal", "top_banner", "slide_in"]);
const ALLOWED_TRIGGER_TYPES = new Set([
  "time_on_page",
  "scroll_percentage",
  "exit_intent",
  "url_match",
]);

function isPlainObject(v) {
  return v !== null && typeof v === "object" && !Array.isArray(v);
}

function validateHttpsUrl(raw, fieldName, errors) {
  if (typeof raw !== "string" || !raw.trim() || raw.length > 1024) {
    errors.push(`${fieldName}: must be a non-empty HTTPS URL (<= 1024 chars)`);
    return;
  }
  let parsed;
  try {
    parsed = new URL(raw.trim());
  } catch {
    errors.push(`${fieldName}: invalid URL syntax`);
    return;
  }
  if (parsed.protocol !== "https:") {
    errors.push(`${fieldName}: must use https:// (got ${parsed.protocol})`);
  }
  if (!parsed.hostname) {
    errors.push(`${fieldName}: must include a valid hostname`);
  }
  if (parsed.username || parsed.password) {
    errors.push(`${fieldName}: must not embed user credentials`);
  }
}

/**
 * Validate a Chatty industry bot starter template JSON object.
 * @param {unknown} doc
 * @returns {{ valid: boolean, errors: string[] }}
 */
export function validateTemplate(doc) {
  const errors = [];
  if (!isPlainObject(doc)) {
    return { valid: false, errors: ["Template root must be a JSON object"] };
  }

  if (doc.schema_version !== "1.0") {
    errors.push(`schema_version: must be "1.0" (got ${JSON.stringify(doc.schema_version)})`);
  }
  if (typeof doc.id !== "string" || !TEMPLATE_ID_RE.test(doc.id)) {
    errors.push("id: must be a 3-64 char lowercase slug (alphanumeric and hyphens)");
  }
  for (const field of ["industry", "name", "description"]) {
    if (typeof doc[field] !== "string" || !doc[field].trim()) {
      errors.push(`${field}: must be a non-empty string`);
    }
  }

  if (doc.recommended_channels !== undefined) {
    if (
      !Array.isArray(doc.recommended_channels) ||
      doc.recommended_channels.some((c) => typeof c !== "string" || !c.trim())
    ) {
      errors.push("recommended_channels: must be an array of non-empty strings");
    }
  }

  if (!isPlainObject(doc.bot)) {
    errors.push("bot: required object");
  } else {
    for (const f of ["name", "welcome_message", "system_instructions"]) {
      if (typeof doc.bot[f] !== "string" || !doc.bot[f].trim()) {
        errors.push(`bot.${f}: must be a non-empty string`);
      }
    }
    if (doc.bot.primary_color !== undefined && !HEX_COLOR_RE.test(String(doc.bot.primary_color))) {
      errors.push("bot.primary_color: must be a 6-digit hex color like #4338CA");
    }
    if (doc.bot.strict_mode !== undefined && typeof doc.bot.strict_mode !== "boolean") {
      errors.push("bot.strict_mode: must be a boolean");
    }
    if (
      doc.bot.lead_capture_enabled !== undefined &&
      typeof doc.bot.lead_capture_enabled !== "boolean"
    ) {
      errors.push("bot.lead_capture_enabled: must be a boolean");
    }
  }

  if (doc.widget !== undefined) {
    if (!isPlainObject(doc.widget)) {
      errors.push("widget: must be an object");
    } else {
      if (
        doc.widget.primary_color !== undefined &&
        !HEX_COLOR_RE.test(String(doc.widget.primary_color))
      ) {
        errors.push("widget.primary_color: must be a 6-digit hex color");
      }
      if (
        doc.widget.position !== undefined &&
        !["left", "right"].includes(String(doc.widget.position))
      ) {
        errors.push('widget.position: must be "left" or "right"');
      }
      if (
        doc.widget.conversation_starters !== undefined &&
        (!Array.isArray(doc.widget.conversation_starters) ||
          doc.widget.conversation_starters.some((s) => typeof s !== "string" || !s.trim()))
      ) {
        errors.push("widget.conversation_starters: must be an array of non-empty strings");
      }
    }
  }

  if (doc.lead_capture !== undefined) {
    if (!isPlainObject(doc.lead_capture)) {
      errors.push("lead_capture: must be an object");
    } else {
      for (const flag of ["enabled", "collect_name", "collect_email", "collect_phone"]) {
        if (doc.lead_capture[flag] !== undefined && typeof doc.lead_capture[flag] !== "boolean") {
          errors.push(`lead_capture.${flag}: must be a boolean`);
        }
      }
    }
  }

  if (doc.guardrails !== undefined) {
    if (!isPlainObject(doc.guardrails)) {
      errors.push("guardrails: must be an object");
    } else {
      if (
        doc.guardrails.strict_mode !== undefined &&
        typeof doc.guardrails.strict_mode !== "boolean"
      ) {
        errors.push("guardrails.strict_mode: must be a boolean");
      }
      for (const arrField of ["blocked_topics", "blocked_keywords"]) {
        if (
          doc.guardrails[arrField] !== undefined &&
          (!Array.isArray(doc.guardrails[arrField]) ||
            doc.guardrails[arrField].some((x) => typeof x !== "string"))
        ) {
          errors.push(`guardrails.${arrField}: must be an array of strings`);
        }
      }
    }
  }

  if (doc.knowledge_base !== undefined) {
    if (!Array.isArray(doc.knowledge_base)) {
      errors.push("knowledge_base: must be an array");
    } else {
      doc.knowledge_base.forEach((item, idx) => {
        if (!isPlainObject(item)) {
          errors.push(`knowledge_base[${idx}]: must be an object`);
          return;
        }
        if (typeof item.name !== "string" || !item.name.trim()) {
          errors.push(`knowledge_base[${idx}].name: required non-empty string`);
        }
        if (!["text", "url"].includes(item.type)) {
          errors.push(`knowledge_base[${idx}].type: must be "text" or "url"`);
        } else if (item.type === "text") {
          if (typeof item.content !== "string" || !item.content.trim()) {
            errors.push(`knowledge_base[${idx}].content: required non-empty string for type="text"`);
          }
        } else if (item.type === "url") {
          validateHttpsUrl(item.url, `knowledge_base[${idx}].url`, errors);
        }
      });
    }
  }

  if (doc.proactive_campaigns !== undefined) {
    if (!Array.isArray(doc.proactive_campaigns)) {
      errors.push("proactive_campaigns: must be an array");
    } else {
      doc.proactive_campaigns.forEach((camp, idx) => {
        if (!isPlainObject(camp)) {
          errors.push(`proactive_campaigns[${idx}]: must be an object`);
          return;
        }
        if (typeof camp.name !== "string" || !camp.name.trim()) {
          errors.push(`proactive_campaigns[${idx}].name: required non-empty string`);
        }
        if (typeof camp.message_content !== "string" || !camp.message_content.trim()) {
          errors.push(`proactive_campaigns[${idx}].message_content: required non-empty string`);
        }
        if (!ALLOWED_CAMPAIGN_TYPES.has(camp.campaign_type)) {
          errors.push(
            `proactive_campaigns[${idx}].campaign_type: must be one of ${[...ALLOWED_CAMPAIGN_TYPES].join(", ")}`,
          );
        }
        if (!ALLOWED_TRIGGER_TYPES.has(camp.trigger_type)) {
          errors.push(
            `proactive_campaigns[${idx}].trigger_type: must be one of ${[...ALLOWED_TRIGGER_TYPES].join(", ")}`,
          );
        }
      });
    }
  }

  if (doc.evaluation_prompts !== undefined) {
    if (!Array.isArray(doc.evaluation_prompts)) {
      errors.push("evaluation_prompts: must be an array");
    } else {
      doc.evaluation_prompts.forEach((ev, idx) => {
        if (!isPlainObject(ev)) {
          errors.push(`evaluation_prompts[${idx}]: must be an object`);
          return;
        }
        if (typeof ev.query !== "string" || !ev.query.trim()) {
          errors.push(`evaluation_prompts[${idx}].query: required non-empty string`);
        }
        if (typeof ev.expected_behavior !== "string" || !ev.expected_behavior.trim()) {
          errors.push(`evaluation_prompts[${idx}].expected_behavior: required non-empty string`);
        }
      });
    }
  }

  return { valid: errors.length === 0, errors };
}

/**
 * Validate a versioned `chatty-plugin.json` manifest (schema v1.0),
 * mirroring `backend/app/services/plugin_platform/manifest.py`.
 * @param {unknown} doc
 * @returns {{ valid: boolean, errors: string[] }}
 */
export function validatePluginManifest(doc) {
  const errors = [];
  if (!isPlainObject(doc)) {
    return { valid: false, errors: ["Plugin manifest root must be a JSON object"] };
  }

  for (const key of Object.keys(doc)) {
    if (!ALLOWED_PLUGIN_TOP_KEYS.has(key)) {
      errors.push(`Unexpected top-level field: "${key}"`);
    }
  }

  if (doc.schema_version !== "1.0") {
    errors.push(`schema_version: must be "1.0" (got ${JSON.stringify(doc.schema_version)})`);
  }

  const cleanId = typeof doc.id === "string" ? doc.id.trim().toLowerCase() : "";
  if (!cleanId || !PLUGIN_ID_RE.test(cleanId)) {
    errors.push("id: must be a 3-64 char lowercase slug (alphanumeric, '.', '_', '-')");
  }

  const cleanVer = typeof doc.version === "string" ? doc.version.trim() : "";
  if (!cleanVer || !SEMVER_RE.test(cleanVer)) {
    errors.push(`version: must be valid SemVer (got ${JSON.stringify(doc.version)})`);
  }

  if (typeof doc.name !== "string" || !doc.name.trim() || doc.name.length > 120) {
    errors.push("name: must be a non-empty string (<= 120 chars)");
  }

  if (doc.description !== undefined && (typeof doc.description !== "string" || doc.description.length > 1000)) {
    errors.push("description: must be a string (<= 1000 chars)");
  }

  if (!["http_webhook", "remote_mcp"].includes(doc.runtime)) {
    errors.push('runtime: must be "http_webhook" or "remote_mcp"');
  }

  validateHttpsUrl(doc.endpoint_url, "endpoint_url", errors);

  if (doc.scopes !== undefined) {
    if (!Array.isArray(doc.scopes)) {
      errors.push("scopes: must be an array of strings");
    } else {
      for (const s of doc.scopes) {
        if (typeof s !== "string" || !ALLOWED_PLUGIN_SCOPES.has(s.trim())) {
          errors.push(`scopes: unsupported scope ${JSON.stringify(s)}`);
        }
      }
    }
  }

  if (doc.tools !== undefined) {
    if (!Array.isArray(doc.tools)) {
      errors.push("tools: must be an array");
    } else {
      const seenTools = new Set();
      doc.tools.forEach((t, idx) => {
        if (!isPlainObject(t)) {
          errors.push(`tools[${idx}]: must be an object`);
          return;
        }
        const name = typeof t.name === "string" ? t.name.trim() : "";
        if (!name || !TOOL_NAME_RE.test(name)) {
          errors.push(`tools[${idx}].name: must match ${TOOL_NAME_RE}`);
        } else if (seenTools.has(name)) {
          errors.push(`tools[${idx}].name: duplicate tool name "${name}"`);
        } else {
          seenTools.add(name);
        }
        if (typeof t.description !== "string" || !t.description.trim() || t.description.length > 512) {
          errors.push(`tools[${idx}].description: must be a non-empty string (<= 512 chars)`);
        }
        if (t.timeout_ms !== undefined && (!Number.isInteger(t.timeout_ms) || t.timeout_ms < 500 || t.timeout_ms > 30000)) {
          errors.push(`tools[${idx}].timeout_ms: must be an integer in [500, 30000]`);
        }
      });
    }
  }

  if (doc.hooks !== undefined) {
    if (!Array.isArray(doc.hooks)) {
      errors.push("hooks: must be an array");
    } else {
      doc.hooks.forEach((h, idx) => {
        if (!isPlainObject(h)) {
          errors.push(`hooks[${idx}]: must be an object`);
          return;
        }
        if (!LIFECYCLE_HOOK_EVENTS.has(h.event)) {
          errors.push(
            `hooks[${idx}].event: unsupported lifecycle hook ${JSON.stringify(h.event)}`,
          );
        }
        if (h.url !== undefined && h.url !== null) {
          validateHttpsUrl(h.url, `hooks[${idx}].url`, errors);
        }
        if (h.path !== undefined && h.path !== null) {
          if (typeof h.path !== "string" || !h.path.startsWith("/") || h.path.includes("..")) {
            errors.push(`hooks[${idx}].path: must start with "/" and must not contain ".."`);
          }
        }
        if (h.timeout_ms !== undefined && (!Number.isInteger(h.timeout_ms) || h.timeout_ms < 250 || h.timeout_ms > 10000)) {
          errors.push(`hooks[${idx}].timeout_ms: must be an integer in [250, 10000]`);
        }
        if (h.failure_policy !== undefined && !["fail_open", "fail_closed"].includes(h.failure_policy)) {
          errors.push(`hooks[${idx}].failure_policy: must be "fail_open" or "fail_closed"`);
        }
      });
    }
  }

  if (doc.channels !== undefined) {
    if (!Array.isArray(doc.channels)) {
      errors.push("channels: must be an array");
    } else {
      const seenSlugs = new Set();
      doc.channels.forEach((c, idx) => {
        if (!isPlainObject(c)) {
          errors.push(`channels[${idx}]: must be an object`);
          return;
        }
        const slug = typeof c.slug === "string" ? c.slug.trim().toLowerCase() : "";
        if (!slug || !CHANNEL_SLUG_RE.test(slug)) {
          errors.push(`channels[${idx}].slug: must be 3-48 lowercase alphanumeric/underscore/hyphen chars`);
        } else if (seenSlugs.has(slug)) {
          errors.push(`channels[${idx}].slug: duplicate channel slug "${slug}"`);
        } else {
          seenSlugs.add(slug);
        }
        if (typeof c.name !== "string" || !c.name.trim() || c.name.length > 120) {
          errors.push(`channels[${idx}].name: required non-empty string (<= 120 chars)`);
        }
        if (c.outbound_url !== undefined && c.outbound_url !== null) {
          validateHttpsUrl(c.outbound_url, `channels[${idx}].outbound_url`, errors);
        }
      });
    }
  }

  if (doc.external_kb !== undefined && doc.external_kb !== null) {
    if (!isPlainObject(doc.external_kb)) {
      errors.push("external_kb: must be an object");
    } else {
      validateHttpsUrl(doc.external_kb.endpoint_url, "external_kb.endpoint_url", errors);
      if (
        doc.external_kb.timeout_ms !== undefined &&
        (!Number.isInteger(doc.external_kb.timeout_ms) ||
          doc.external_kb.timeout_ms < 500 ||
          doc.external_kb.timeout_ms > 15000)
      ) {
        errors.push("external_kb.timeout_ms: must be an integer in [500, 15000]");
      }
      if (
        doc.external_kb.max_results !== undefined &&
        (!Number.isInteger(doc.external_kb.max_results) ||
          doc.external_kb.max_results < 1 ||
          doc.external_kb.max_results > 20)
      ) {
        errors.push("external_kb.max_results: must be an integer in [1, 20]");
      }
    }
  }

  return { valid: errors.length === 0, errors };
}
