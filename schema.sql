-- ==============================================================================
-- ieWebNative PostgreSQL Schema (Self-Hosted / Render Blueprint)
-- ==============================================================================
-- Note: app.py also runs CREATE TABLE IF NOT EXISTS automatically on startup,
-- so this file serves as both a reference and manual initialization script.
-- ==============================================================================

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    picture TEXT,
    role TEXT DEFAULT 'user',
    subscription_status TEXT DEFAULT 'inactive',
    subscription_expiry BIGINT DEFAULT NULL,
    plan_id TEXT DEFAULT NULL,
    plan_name TEXT DEFAULT NULL,
    features_json TEXT DEFAULT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    name TEXT NOT NULL,
    web_url TEXT,
    description TEXT,
    app_version TEXT DEFAULT '1.0.0',
    build_number INTEGER DEFAULT 1,
    package_name TEXT,
    icon_url TEXT,
    splash_url TEXT,
    settings_json TEXT,
    keystore_json TEXT,
    apple_json TEXT,
    builds_json TEXT,
    error_url TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS builds (
    id TEXT PRIMARY KEY,
    project_id TEXT,
    user_id TEXT NOT NULL,
    app_name TEXT,
    platform TEXT NOT NULL,
    status TEXT NOT NULL,
    outputs_json TEXT,
    artifacts_json TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS subscription_requests (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    email TEXT NOT NULL,
    months_requested INTEGER NOT NULL,
    receipt_url TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at BIGINT NOT NULL,
    plan_id TEXT DEFAULT NULL,
    plan_name TEXT DEFAULT NULL,
    features_json TEXT DEFAULT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);

-- Indexes for fast lookups
CREATE INDEX IF NOT EXISTS idx_users_email ON users (email);
CREATE INDEX IF NOT EXISTS idx_users_role ON users (role);
CREATE INDEX IF NOT EXISTS idx_projects_user_id ON projects (user_id);
CREATE INDEX IF NOT EXISTS idx_builds_user_id ON builds (user_id);
CREATE INDEX IF NOT EXISTS idx_builds_project_id ON builds (project_id);
CREATE INDEX IF NOT EXISTS idx_sub_requests_user_id ON subscription_requests (user_id);
CREATE INDEX IF NOT EXISTS idx_sub_requests_status ON subscription_requests (status);
