-- ==============================================================================
-- Migration: Enterprise Hybrid RAG, Multi-Tenant IAM (Orgs/SSO/SCIM/Hash-Chained
-- Audit), True Plugin & Extensibility Platform, and Public Anon RLS Hardening
-- ==============================================================================

CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- ------------------------------------------------------------------------------
-- 1. Hybrid Vector + BM25 RAG: public.chatty_source_chunks + RRF RPC
-- ------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.chatty_source_chunks (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  bot_id uuid NOT NULL REFERENCES public.chatty_bots(id) ON DELETE CASCADE,
  source_id uuid,
  chunk_index int NOT NULL DEFAULT 0,
  content text NOT NULL,
  content_tsv tsvector GENERATED ALWAYS AS (
    to_tsvector('english', coalesce(content, ''))
  ) STORED,
  embedding vector(768),
  metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_chatty_source_chunks_bot_source_chunk UNIQUE (bot_id, source_id, chunk_index)
);

CREATE INDEX IF NOT EXISTS idx_chatty_source_chunks_embedding_hnsw
  ON public.chatty_source_chunks
  USING hnsw (embedding vector_cosine_ops)
  WITH (m = 16, ef_construction = 64);

CREATE INDEX IF NOT EXISTS idx_chatty_source_chunks_tsv
  ON public.chatty_source_chunks
  USING gin (content_tsv);

CREATE INDEX IF NOT EXISTS idx_chatty_source_chunks_bot_source
  ON public.chatty_source_chunks (bot_id, source_id);

-- Replace legacy partial unique index (which causes PG 42P10 on PostgREST ON CONFLICT upserts)
-- with a non-partial UNIQUE (bot_id, source_id, chunk_index) constraint.
DROP INDEX IF EXISTS public.uq_chatty_source_chunks_bot_source_idx;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1
    FROM pg_constraint
    WHERE conname = 'uq_chatty_source_chunks_bot_source_chunk'
      AND conrelid = 'public.chatty_source_chunks'::regclass
  ) THEN
    ALTER TABLE public.chatty_source_chunks
      ADD CONSTRAINT uq_chatty_source_chunks_bot_source_chunk
      UNIQUE (bot_id, source_id, chunk_index);
  END IF;
END $$;

ALTER TABLE public.chatty_source_chunks ENABLE ROW LEVEL SECURITY;
GRANT ALL ON public.chatty_source_chunks TO service_role;

DROP POLICY IF EXISTS "service_role_full_access_source_chunks" ON public.chatty_source_chunks;
CREATE POLICY "service_role_full_access_source_chunks"
  ON public.chatty_source_chunks
  FOR ALL
  TO service_role
  USING (true)
  WITH CHECK (true);

DROP POLICY IF EXISTS "owners_manage_source_chunks" ON public.chatty_source_chunks;
CREATE POLICY "owners_manage_source_chunks"
  ON public.chatty_source_chunks
  FOR ALL
  TO authenticated
  USING (
    bot_id IN (SELECT id FROM public.chatty_bots WHERE user_id = (SELECT auth.uid()))
  )
  WITH CHECK (
    bot_id IN (SELECT id FROM public.chatty_bots WHERE user_id = (SELECT auth.uid()))
  );

CREATE OR REPLACE FUNCTION public.match_source_chunks_hybrid(
  p_bot_id uuid,
  p_query_embedding vector(768),
  p_query_text text,
  p_match_count int DEFAULT 8,
  p_rrf_k int DEFAULT 60
)
RETURNS TABLE (
  id uuid,
  bot_id uuid,
  source_id uuid,
  chunk_index int,
  content text,
  metadata jsonb,
  vector_similarity double precision,
  lexical_rank double precision,
  rrf_score double precision
)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public, extensions, pg_temp
AS $$
  WITH params AS (
    SELECT
      GREATEST(COALESCE(p_match_count, 8), 1) AS lim,
      GREATEST(COALESCE(p_rrf_k, 60), 1) AS k,
      NULLIF(btrim(COALESCE(p_query_text, '')), '') AS clean_query
  ),
  vector_hits AS (
    SELECT
      c.id,
      (1.0 - (c.embedding <=> p_query_embedding))::double precision AS vector_similarity,
      row_number() OVER (ORDER BY c.embedding <=> p_query_embedding ASC) AS v_rank
    FROM public.chatty_source_chunks c, params p
    WHERE c.bot_id = p_bot_id
      AND p_query_embedding IS NOT NULL
      AND c.embedding IS NOT NULL
    ORDER BY c.embedding <=> p_query_embedding ASC
    LIMIT (SELECT GREATEST(lim * 4, 24) FROM params)
  ),
  lexical_hits AS (
    SELECT
      c.id,
      ts_rank_cd(
        c.content_tsv,
        websearch_to_tsquery('english', p.clean_query)
      )::double precision AS lexical_rank,
      row_number() OVER (
        ORDER BY ts_rank_cd(
          c.content_tsv,
          websearch_to_tsquery('english', p.clean_query)
        ) DESC
      ) AS l_rank
    FROM public.chatty_source_chunks c, params p
    WHERE c.bot_id = p_bot_id
      AND p.clean_query IS NOT NULL
      AND c.content_tsv @@ websearch_to_tsquery('english', p.clean_query)
    ORDER BY lexical_rank DESC
    LIMIT (SELECT GREATEST(lim * 4, 24) FROM params)
  ),
  fused AS (
    SELECT
      COALESCE(v.id, l.id) AS chunk_id,
      COALESCE(v.vector_similarity, 0.0)::double precision AS vector_similarity,
      COALESCE(l.lexical_rank, 0.0)::double precision AS lexical_rank,
      (
        COALESCE(1.0 / ((SELECT k FROM params) + v.v_rank), 0.0) +
        COALESCE(1.0 / ((SELECT k FROM params) + l.l_rank), 0.0)
      )::double precision AS rrf_score
    FROM vector_hits v
    FULL OUTER JOIN lexical_hits l ON v.id = l.id
  )
  SELECT
    c.id,
    c.bot_id,
    c.source_id,
    c.chunk_index,
    c.content,
    c.metadata,
    f.vector_similarity,
    f.lexical_rank,
    f.rrf_score
  FROM fused f
  JOIN public.chatty_source_chunks c ON c.id = f.chunk_id
  ORDER BY f.rrf_score DESC, f.vector_similarity DESC
  LIMIT (SELECT lim FROM params);
$$;

REVOKE ALL ON FUNCTION public.match_source_chunks_hybrid(uuid, vector(768), text, int, int)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.match_source_chunks_hybrid(uuid, vector(768), text, int, int)
  TO service_role;


-- ------------------------------------------------------------------------------
-- 2. Upgrade document_chunks Vector Index: IVFFlat -> HNSW
-- ------------------------------------------------------------------------------
DROP INDEX IF EXISTS public.idx_document_chunks_cosine;

DO $$
DECLARE
  idx_rec record;
BEGIN
  FOR idx_rec IN
    SELECT schemaname, indexname
    FROM pg_indexes
    WHERE schemaname = 'public'
      AND tablename = 'document_chunks'
      AND indexdef ILIKE '%USING ivfflat%'
  LOOP
    EXECUTE format('DROP INDEX IF EXISTS %I.%I', idx_rec.schemaname, idx_rec.indexname);
  END LOOP;
END $$;

DO $$
BEGIN
  IF to_regclass('public.document_chunks') IS NOT NULL THEN
    CREATE INDEX IF NOT EXISTS idx_document_chunks_embedding_hnsw
      ON public.document_chunks
      USING hnsw (embedding vector_cosine_ops)
      WITH (m = 16, ef_construction = 64);
  END IF;
END $$;


-- ------------------------------------------------------------------------------
-- 3. Drop Public Anon RLS Leaks (Backend-Mediated Access Only)
-- ------------------------------------------------------------------------------
DROP POLICY IF EXISTS "Public widget read access to media items" ON public.chatty_media_items;
DROP POLICY IF EXISTS "Public can view kb categories" ON public.chatty_kb_categories;
DROP POLICY IF EXISTS "Public can submit feedback" ON public.chatty_kb_feedback;
DROP POLICY IF EXISTS "Public can record searches" ON public.chatty_kb_searches;

DO $$
DECLARE
  pol record;
BEGIN
  FOR pol IN
    SELECT schemaname, tablename, policyname
    FROM pg_policies
    WHERE schemaname = 'public'
      AND tablename IN (
        'chatty_media_items',
        'chatty_kb_categories',
        'chatty_kb_feedback',
        'chatty_kb_searches'
      )
      AND 'anon' = ANY(roles)
      AND (
        lower(coalesce(qual, '')) IN ('true', '(true)')
        OR lower(coalesce(with_check, '')) IN ('true', '(true)')
      )
  LOOP
    EXECUTE format(
      'DROP POLICY IF EXISTS %I ON %I.%I',
      pol.policyname,
      pol.schemaname,
      pol.tablename
    );
  END LOOP;
END $$;

DO $$
BEGIN
  IF to_regclass('public.chatty_kb_categories') IS NOT NULL THEN
    DROP POLICY IF EXISTS "service_role_full_access_kb_categories" ON public.chatty_kb_categories;
    CREATE POLICY "service_role_full_access_kb_categories"
      ON public.chatty_kb_categories FOR ALL TO service_role USING (true) WITH CHECK (true);
  END IF;
  IF to_regclass('public.chatty_kb_feedback') IS NOT NULL THEN
    DROP POLICY IF EXISTS "service_role_full_access_kb_feedback" ON public.chatty_kb_feedback;
    CREATE POLICY "service_role_full_access_kb_feedback"
      ON public.chatty_kb_feedback FOR ALL TO service_role USING (true) WITH CHECK (true);
  END IF;
  IF to_regclass('public.chatty_kb_searches') IS NOT NULL THEN
    DROP POLICY IF EXISTS "service_role_full_access_kb_searches" ON public.chatty_kb_searches;
    CREATE POLICY "service_role_full_access_kb_searches"
      ON public.chatty_kb_searches FOR ALL TO service_role USING (true) WITH CHECK (true);
  END IF;
END $$;


-- ------------------------------------------------------------------------------
-- 4. Enterprise Multi-Tenant IAM (Orgs, RBAC Members, SSO, SCIM, Audit Chain)
-- ------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.chatty_organizations (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name text NOT NULL,
  slug text NOT NULL UNIQUE,
  owner_user_id uuid NOT NULL,
  plan text NOT NULL DEFAULT 'free',
  settings jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_chatty_organizations_owner
  ON public.chatty_organizations (owner_user_id);

CREATE TABLE IF NOT EXISTS public.chatty_organization_members (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id uuid NOT NULL REFERENCES public.chatty_organizations(id) ON DELETE CASCADE,
  user_id uuid,
  email text NOT NULL,
  display_name text,
  role text NOT NULL DEFAULT 'member' CHECK (
    role IN ('owner', 'admin', 'billing_admin', 'member', 'viewer')
  ),
  active boolean NOT NULL DEFAULT true,
  external_id text,
  scim_meta jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_chatty_org_member_email UNIQUE (org_id, email)
);

CREATE INDEX IF NOT EXISTS idx_chatty_org_members_org_role
  ON public.chatty_organization_members (org_id, role);
CREATE INDEX IF NOT EXISTS idx_chatty_org_members_user
  ON public.chatty_organization_members (user_id);

CREATE TABLE IF NOT EXISTS public.chatty_sso_connections (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id uuid NOT NULL REFERENCES public.chatty_organizations(id) ON DELETE CASCADE,
  protocol text NOT NULL CHECK (protocol IN ('saml2', 'oidc')),
  display_name text NOT NULL DEFAULT 'Enterprise SSO',
  entity_id text,
  issuer_url text,
  sso_url text,
  client_id text,
  client_secret_encrypted text,
  x509_cert_pem text,
  claimed_domains text[] NOT NULL DEFAULT '{}',
  verified_domains text[] NOT NULL DEFAULT '{}',
  domain_verification_token text,
  enforced boolean NOT NULL DEFAULT false,
  enabled boolean NOT NULL DEFAULT true,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE public.chatty_sso_connections
  ADD COLUMN IF NOT EXISTS claimed_domains text[] NOT NULL DEFAULT '{}';
ALTER TABLE public.chatty_sso_connections
  ADD COLUMN IF NOT EXISTS domain_verification_token text;

CREATE INDEX IF NOT EXISTS idx_chatty_sso_connections_org
  ON public.chatty_sso_connections (org_id);
CREATE INDEX IF NOT EXISTS idx_chatty_sso_connections_domains
  ON public.chatty_sso_connections USING gin (verified_domains);

CREATE TABLE IF NOT EXISTS public.chatty_scim_tokens (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id uuid NOT NULL REFERENCES public.chatty_organizations(id) ON DELETE CASCADE,
  name text NOT NULL DEFAULT 'SCIM Provisioning Token',
  token_hash text NOT NULL UNIQUE,
  prefix text NOT NULL,
  created_by uuid,
  last_used_at timestamptz,
  revoked_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_chatty_scim_tokens_org
  ON public.chatty_scim_tokens (org_id);

CREATE TABLE IF NOT EXISTS public.chatty_audit_chain (
  seq bigserial PRIMARY KEY,
  org_id uuid REFERENCES public.chatty_organizations(id) ON DELETE CASCADE,
  bot_id uuid REFERENCES public.chatty_bots(id) ON DELETE SET NULL,
  actor_id text,
  action text NOT NULL,
  resource_type text NOT NULL,
  resource_id text,
  payload jsonb NOT NULL DEFAULT '{}'::jsonb,
  prev_hash text NOT NULL,
  entry_hash text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_chatty_audit_chain_org_seq
  ON public.chatty_audit_chain (org_id, seq ASC);
CREATE INDEX IF NOT EXISTS idx_chatty_audit_chain_bot_seq
  ON public.chatty_audit_chain (bot_id, seq ASC);
CREATE UNIQUE INDEX IF NOT EXISTS uq_chatty_audit_chain_org_prev_hash
  ON public.chatty_audit_chain (org_id, prev_hash)
  WHERE org_id IS NOT NULL;

ALTER TABLE public.chatty_bots
  ADD COLUMN IF NOT EXISTS organization_id uuid REFERENCES public.chatty_organizations(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_chatty_bots_organization
  ON public.chatty_bots (organization_id);


-- ------------------------------------------------------------------------------
-- 5. Enterprise Plugin & Extensibility Platform Tables
-- ------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.chatty_external_mcp_servers (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  bot_id uuid NOT NULL REFERENCES public.chatty_bots(id) ON DELETE CASCADE,
  name text NOT NULL,
  url text NOT NULL,
  auth_type text NOT NULL DEFAULT 'none' CHECK (
    auth_type IN ('none', 'bearer', 'api_key', 'basic')
  ),
  auth_header text NOT NULL DEFAULT 'Authorization',
  auth_secret_encrypted text,
  allowed_tools text[] NOT NULL DEFAULT '{}',
  timeout_ms int NOT NULL DEFAULT 8000 CHECK (timeout_ms BETWEEN 500 AND 30000),
  enabled boolean NOT NULL DEFAULT true,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_chatty_ext_mcp_bot
  ON public.chatty_external_mcp_servers (bot_id, enabled);

CREATE TABLE IF NOT EXISTS public.chatty_custom_channels (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  slug text NOT NULL,
  bot_id uuid NOT NULL REFERENCES public.chatty_bots(id) ON DELETE CASCADE,
  name text NOT NULL DEFAULT 'Custom Channel',
  outbound_webhook_url text NOT NULL,
  signing_secret_encrypted text NOT NULL,
  capabilities jsonb NOT NULL DEFAULT '{}'::jsonb,
  enabled boolean NOT NULL DEFAULT true,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_chatty_custom_channels_bot_slug UNIQUE (bot_id, slug)
);

CREATE INDEX IF NOT EXISTS idx_chatty_custom_channels_bot
  ON public.chatty_custom_channels (bot_id, enabled);

CREATE TABLE IF NOT EXISTS public.chatty_installed_plugins (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  bot_id uuid NOT NULL REFERENCES public.chatty_bots(id) ON DELETE CASCADE,
  plugin_id text NOT NULL,
  version text NOT NULL,
  manifest jsonb NOT NULL DEFAULT '{}'::jsonb,
  config_encrypted text,
  signing_secret_encrypted text,
  enabled boolean NOT NULL DEFAULT true,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_chatty_installed_plugins_bot_plugin UNIQUE (bot_id, plugin_id)
);

CREATE INDEX IF NOT EXISTS idx_chatty_installed_plugins_bot
  ON public.chatty_installed_plugins (bot_id, enabled);


-- ------------------------------------------------------------------------------
-- 6. Row-Level Security (RLS) on All New Enterprise & Plugin Tables
-- ------------------------------------------------------------------------------
ALTER TABLE public.chatty_organizations ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.chatty_organization_members ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.chatty_sso_connections ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.chatty_scim_tokens ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.chatty_audit_chain ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.chatty_external_mcp_servers ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.chatty_custom_channels ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.chatty_installed_plugins ENABLE ROW LEVEL SECURITY;

GRANT ALL ON public.chatty_organizations TO service_role;
GRANT ALL ON public.chatty_organization_members TO service_role;
GRANT ALL ON public.chatty_sso_connections TO service_role;
GRANT ALL ON public.chatty_scim_tokens TO service_role;
GRANT ALL ON public.chatty_audit_chain TO service_role;
GRANT ALL ON public.chatty_external_mcp_servers TO service_role;
GRANT ALL ON public.chatty_custom_channels TO service_role;
GRANT ALL ON public.chatty_installed_plugins TO service_role;

-- Service role full access policies
DROP POLICY IF EXISTS "service_role_full_access_organizations" ON public.chatty_organizations;
CREATE POLICY "service_role_full_access_organizations"
  ON public.chatty_organizations FOR ALL TO service_role USING (true) WITH CHECK (true);

DROP POLICY IF EXISTS "service_role_full_access_org_members" ON public.chatty_organization_members;
CREATE POLICY "service_role_full_access_org_members"
  ON public.chatty_organization_members FOR ALL TO service_role USING (true) WITH CHECK (true);

DROP POLICY IF EXISTS "service_role_full_access_sso_connections" ON public.chatty_sso_connections;
CREATE POLICY "service_role_full_access_sso_connections"
  ON public.chatty_sso_connections FOR ALL TO service_role USING (true) WITH CHECK (true);

DROP POLICY IF EXISTS "service_role_full_access_scim_tokens" ON public.chatty_scim_tokens;
CREATE POLICY "service_role_full_access_scim_tokens"
  ON public.chatty_scim_tokens FOR ALL TO service_role USING (true) WITH CHECK (true);

DROP POLICY IF EXISTS "service_role_full_access_audit_chain" ON public.chatty_audit_chain;
CREATE POLICY "service_role_full_access_audit_chain"
  ON public.chatty_audit_chain FOR ALL TO service_role USING (true) WITH CHECK (true);

DROP POLICY IF EXISTS "service_role_full_access_ext_mcp" ON public.chatty_external_mcp_servers;
CREATE POLICY "service_role_full_access_ext_mcp"
  ON public.chatty_external_mcp_servers FOR ALL TO service_role USING (true) WITH CHECK (true);

DROP POLICY IF EXISTS "service_role_full_access_custom_channels" ON public.chatty_custom_channels;
CREATE POLICY "service_role_full_access_custom_channels"
  ON public.chatty_custom_channels FOR ALL TO service_role USING (true) WITH CHECK (true);

DROP POLICY IF EXISTS "service_role_full_access_installed_plugins" ON public.chatty_installed_plugins;
CREATE POLICY "service_role_full_access_installed_plugins"
  ON public.chatty_installed_plugins FOR ALL TO service_role USING (true) WITH CHECK (true);

-- SECURITY DEFINER org-membership helpers prevent PG 42P17 infinite RLS recursion
-- between chatty_organizations and chatty_organization_members.
CREATE OR REPLACE FUNCTION public.is_org_member(p_org_id uuid)
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public
AS $$
  SELECT EXISTS (
    SELECT 1
    FROM public.chatty_organizations o
    WHERE o.id = p_org_id
      AND o.owner_user_id = (SELECT auth.uid())
  )
  OR EXISTS (
    SELECT 1
    FROM public.chatty_organization_members m
    WHERE m.org_id = p_org_id
      AND m.user_id = (SELECT auth.uid())
      AND m.active = true
  );
$$;

CREATE OR REPLACE FUNCTION public.is_org_admin(p_org_id uuid)
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public
AS $$
  SELECT EXISTS (
    SELECT 1
    FROM public.chatty_organizations o
    WHERE o.id = p_org_id
      AND o.owner_user_id = (SELECT auth.uid())
  )
  OR EXISTS (
    SELECT 1
    FROM public.chatty_organization_members m
    WHERE m.org_id = p_org_id
      AND m.user_id = (SELECT auth.uid())
      AND m.active = true
      AND m.role IN ('owner', 'admin')
  );
$$;

REVOKE ALL ON FUNCTION public.is_org_member(uuid) FROM PUBLIC, anon;
GRANT EXECUTE ON FUNCTION public.is_org_member(uuid) TO authenticated, service_role;

REVOKE ALL ON FUNCTION public.is_org_admin(uuid) FROM PUBLIC, anon;
GRANT EXECUTE ON FUNCTION public.is_org_admin(uuid) TO authenticated, service_role;

-- Authenticated tenant-scoped policies using SECURITY DEFINER helpers (zero 42P17 recursion)
DROP POLICY IF EXISTS "org_members_view_organizations" ON public.chatty_organizations;
CREATE POLICY "org_members_view_organizations"
  ON public.chatty_organizations
  FOR SELECT
  TO authenticated
  USING (public.is_org_member(id));

DROP POLICY IF EXISTS "org_owners_manage_organizations" ON public.chatty_organizations;
CREATE POLICY "org_owners_manage_organizations"
  ON public.chatty_organizations
  FOR ALL
  TO authenticated
  USING (owner_user_id = (SELECT auth.uid()))
  WITH CHECK (owner_user_id = (SELECT auth.uid()));

DROP POLICY IF EXISTS "org_members_view_members" ON public.chatty_organization_members;
CREATE POLICY "org_members_view_members"
  ON public.chatty_organization_members
  FOR SELECT
  TO authenticated
  USING (public.is_org_member(org_id));

DROP POLICY IF EXISTS "org_admins_manage_members" ON public.chatty_organization_members;
CREATE POLICY "org_admins_manage_members"
  ON public.chatty_organization_members
  FOR ALL
  TO authenticated
  USING (public.is_org_admin(org_id))
  WITH CHECK (public.is_org_admin(org_id));

DROP POLICY IF EXISTS "org_owners_manage_sso" ON public.chatty_sso_connections;
CREATE POLICY "org_owners_manage_sso"
  ON public.chatty_sso_connections
  FOR ALL
  TO authenticated
  USING (public.is_org_admin(org_id))
  WITH CHECK (public.is_org_admin(org_id));

DROP POLICY IF EXISTS "org_owners_manage_scim_tokens" ON public.chatty_scim_tokens;
CREATE POLICY "org_owners_manage_scim_tokens"
  ON public.chatty_scim_tokens
  FOR ALL
  TO authenticated
  USING (public.is_org_admin(org_id))
  WITH CHECK (public.is_org_admin(org_id));

DROP POLICY IF EXISTS "org_owners_read_audit_chain" ON public.chatty_audit_chain;
CREATE POLICY "org_owners_read_audit_chain"
  ON public.chatty_audit_chain
  FOR SELECT
  TO authenticated
  USING (public.is_org_admin(org_id));

DROP POLICY IF EXISTS "owners_manage_external_mcp_servers" ON public.chatty_external_mcp_servers;
CREATE POLICY "owners_manage_external_mcp_servers"
  ON public.chatty_external_mcp_servers
  FOR ALL
  TO authenticated
  USING (
    bot_id IN (SELECT id FROM public.chatty_bots WHERE user_id = (SELECT auth.uid()))
  )
  WITH CHECK (
    bot_id IN (SELECT id FROM public.chatty_bots WHERE user_id = (SELECT auth.uid()))
  );

DROP POLICY IF EXISTS "owners_manage_custom_channels" ON public.chatty_custom_channels;
CREATE POLICY "owners_manage_custom_channels"
  ON public.chatty_custom_channels
  FOR ALL
  TO authenticated
  USING (
    bot_id IN (SELECT id FROM public.chatty_bots WHERE user_id = (SELECT auth.uid()))
  )
  WITH CHECK (
    bot_id IN (SELECT id FROM public.chatty_bots WHERE user_id = (SELECT auth.uid()))
  );

DROP POLICY IF EXISTS "owners_manage_installed_plugins" ON public.chatty_installed_plugins;
CREATE POLICY "owners_manage_installed_plugins"
  ON public.chatty_installed_plugins
  FOR ALL
  TO authenticated
  USING (
    bot_id IN (SELECT id FROM public.chatty_bots WHERE user_id = (SELECT auth.uid()))
  )
  WITH CHECK (
    bot_id IN (SELECT id FROM public.chatty_bots WHERE user_id = (SELECT auth.uid()))
  );
