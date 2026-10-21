CREATE TABLE IF NOT EXISTS users (
  id BIGINT PRIMARY KEY,
  vk_id BIGINT,
  vk_name TEXT,
  token_encrypted TEXT,
  scopes BIGINT NOT NULL DEFAULT 0,
  connection_generation INT NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'disconnected',
  state TEXT NOT NULL DEFAULT 'menu',
  state_data JSONB NOT NULL DEFAULT '{}',
  state_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS accounts (
  vk_id BIGINT PRIMARY KEY,
  next_send_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  blocked_reason TEXT
);
CREATE TABLE IF NOT EXISTS categories (
  id BIGSERIAL PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  created_by BIGINT REFERENCES users(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS groups (
  id BIGINT PRIMARY KEY,
  title TEXT NOT NULL,
  screen_name TEXT NOT NULL,
  can_post BOOLEAN NOT NULL DEFAULT false,
  checked_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS user_groups (
  user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  group_id BIGINT NOT NULL REFERENCES groups(id),
  category_id BIGINT NOT NULL REFERENCES categories(id),
  approved BOOLEAN NOT NULL DEFAULT false,
  enabled BOOLEAN NOT NULL DEFAULT true,
  mode TEXT NOT NULL DEFAULT 'auto' CHECK (mode IN ('auto','manual')),
  min_interval INT NOT NULL DEFAULT 5 CHECK (min_interval >= 5),
  added_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (user_id,group_id,category_id)
);
CREATE TABLE IF NOT EXISTS campaigns (
  id UUID PRIMARY KEY,
  user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  vk_id BIGINT NOT NULL,
  generation INT NOT NULL,
  request_key TEXT NOT NULL UNIQUE,
  category_id BIGINT NOT NULL REFERENCES categories(id),
  body TEXT NOT NULL,
  photos JSONB NOT NULL DEFAULT '[]',
  attachments TEXT,
  content_hash TEXT NOT NULL,
  interval_seconds INT NOT NULL CHECK (interval_seconds BETWEEN 5 AND 60),
  status TEXT NOT NULL DEFAULT 'draft',
  pause_reason TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_campaign_per_user ON campaigns(user_id) WHERE status IN ('queued','running');
CREATE TABLE IF NOT EXISTS deliveries (
  id UUID PRIMARY KEY,
  campaign_id UUID NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
  group_id BIGINT NOT NULL,
  title TEXT NOT NULL,
  screen_name TEXT NOT NULL,
  mode TEXT NOT NULL,
  min_interval INT NOT NULL DEFAULT 5,
  status TEXT NOT NULL DEFAULT 'pending',
  attempts INT NOT NULL DEFAULT 0,
  not_before TIMESTAMPTZ NOT NULL DEFAULT now(),
  post_id BIGINT,
  error_code TEXT,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (campaign_id, group_id)
);
CREATE INDEX IF NOT EXISTS deliveries_ready ON deliveries(status,not_before);
CREATE TABLE IF NOT EXISTS post_history (
  delivery_id UUID PRIMARY KEY REFERENCES deliveries(id) ON DELETE CASCADE,
  vk_id BIGINT NOT NULL,
  group_id BIGINT NOT NULL,
  content_hash TEXT NOT NULL,
  posted_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS history_dedup ON post_history(vk_id,group_id,content_hash,posted_at);
CREATE TABLE IF NOT EXISTS notifications (
  id BIGSERIAL PRIMARY KEY,
  user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  event_key TEXT UNIQUE NOT NULL,
  body TEXT NOT NULL,
  campaign_id UUID REFERENCES campaigns(id) ON DELETE CASCADE,
  attempts INT NOT NULL DEFAULT 0,
  next_attempt TIMESTAMPTZ NOT NULL DEFAULT now(),
  status TEXT NOT NULL DEFAULT 'pending'
);
CREATE TABLE IF NOT EXISTS processed_updates (id BIGINT PRIMARY KEY, created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
