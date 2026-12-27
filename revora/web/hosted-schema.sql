BEGIN;
CREATE TABLE actions (
        id TEXT PRIMARY KEY,
        action_type TEXT,
        agent TEXT,
        details_json TEXT DEFAULT '{}',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
CREATE TABLE agent_requests (id INTEGER PRIMARY KEY AUTOINCREMENT,
      method TEXT NOT NULL, path TEXT NOT NULL, status INTEGER DEFAULT 0,
      created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE campaign_mailboxes (campaign_id TEXT NOT NULL,
      mailbox_id TEXT NOT NULL, PRIMARY KEY (campaign_id, mailbox_id));
CREATE TABLE campaigns (
        id TEXT PRIMARY KEY,
        name TEXT DEFAULT '',
        channel TEXT DEFAULT 'email',
        instantly_campaign_id TEXT DEFAULT '',
        sequence_json TEXT DEFAULT '[]',
        prospect_ids_json TEXT DEFAULT '[]',
        status TEXT DEFAULT 'draft',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
CREATE TABLE companies (
        id TEXT PRIMARY KEY,
        name TEXT DEFAULT '',
        domain TEXT DEFAULT '',
        website TEXT DEFAULT '',
        description TEXT DEFAULT '',
        industry TEXT DEFAULT '',
        company_size TEXT DEFAULT '',
        location TEXT DEFAULT '',
        source TEXT DEFAULT '',
        source_url TEXT DEFAULT '',
        notes TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    , tech_stack_json TEXT DEFAULT '[]', signals_json TEXT DEFAULT '[]', external_id TEXT DEFAULT '', phone TEXT DEFAULT '', prospects_checked_at TIMESTAMP DEFAULT NULL, profile_checked_at TIMESTAMP DEFAULT NULL);
CREATE TABLE consents (id TEXT PRIMARY KEY, prospect_id TEXT DEFAULT '',
      phone TEXT NOT NULL, channel TEXT NOT NULL, status TEXT NOT NULL, source TEXT DEFAULT '',
      evidence TEXT DEFAULT '', recorded_by TEXT DEFAULT 'you',
      created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE conversations (
        id TEXT PRIMARY KEY,
        prospect_id TEXT REFERENCES prospects(id),
        campaign_id TEXT DEFAULT '',
        channel TEXT DEFAULT 'email',
        thread_json TEXT DEFAULT '[]',
        intent TEXT DEFAULT '',
        stage TEXT DEFAULT 'initial_outreach',
        status TEXT DEFAULT 'open',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    , mailbox_id TEXT DEFAULT '');
CREATE TABLE email_patterns (
        domain TEXT PRIMARY KEY,
        pattern TEXT DEFAULT '',
        source TEXT DEFAULT '',
        confidence REAL DEFAULT 0.0,
        mx_type TEXT DEFAULT '',
        is_catch_all INTEGER DEFAULT -1,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
CREATE TABLE event_deliveries (event_id TEXT NOT NULL, endpoint TEXT NOT NULL,
      status TEXT DEFAULT 'retrying', attempts INTEGER DEFAULT 0, response_status INTEGER DEFAULT 0,
      error TEXT DEFAULT '', next_attempt_at TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
      PRIMARY KEY (event_id, endpoint));
CREATE TABLE events (id TEXT PRIMARY KEY, type TEXT NOT NULL,
      payload_json TEXT DEFAULT '{}', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE feedback (
        id TEXT PRIMARY KEY,
        entity_type TEXT DEFAULT '',
        entity_id TEXT DEFAULT '',
        comment TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
CREATE TABLE leads (id TEXT PRIMARY KEY, prospect_id TEXT DEFAULT '',
      source TEXT DEFAULT 'form', via TEXT DEFAULT '', form_name TEXT DEFAULT '',
      email TEXT DEFAULT '', phone TEXT DEFAULT '', name TEXT DEFAULT '',
      message TEXT DEFAULT '', fields_json TEXT DEFAULT '{}', status TEXT DEFAULT 'new',
      note TEXT DEFAULT '', outbox_id TEXT DEFAULT '', conversation_id TEXT DEFAULT '',
      mailbox_id TEXT DEFAULT '', draft_tries INTEGER DEFAULT 0, dedup_key TEXT DEFAULT '',
      created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE mailboxes (id TEXT PRIMARY KEY, address TEXT NOT NULL UNIQUE,
      display_name TEXT DEFAULT '', provider TEXT NOT NULL, connection TEXT NOT NULL,
      state TEXT DEFAULT 'active', paused_reason TEXT DEFAULT '', cap_override INTEGER,
      credential_ref TEXT DEFAULT '', settings_json TEXT DEFAULT '{}',
      warmup_started_at TIMESTAMP, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE meetings (id TEXT PRIMARY KEY, prospect_id TEXT NOT NULL,
      starts_at TIMESTAMP, note TEXT DEFAULT '', recorded_by TEXT DEFAULT 'you',
      status TEXT DEFAULT 'booked', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE mention_watches (id TEXT PRIMARY KEY, term TEXT NOT NULL,
      kind TEXT DEFAULT 'brand', active INTEGER DEFAULT 1, added_by TEXT DEFAULT 'you',
      created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE mentions (id TEXT PRIMARY KEY, watch_id TEXT DEFAULT '',
      term TEXT DEFAULT '', watch_kind TEXT DEFAULT 'brand', source TEXT NOT NULL, url TEXT NOT NULL,
      title TEXT DEFAULT '', body TEXT DEFAULT '', author TEXT DEFAULT '', posted_at TEXT DEFAULT '',
      hint TEXT DEFAULT '', kind TEXT DEFAULT '', status TEXT DEFAULT 'new', reply TEXT DEFAULT '',
      reply_by TEXT DEFAULT '', note TEXT DEFAULT '', prospect_id TEXT DEFAULT '',
      found_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE observations (
        id TEXT PRIMARY KEY,
        company_id TEXT DEFAULT '',
        prospect_id TEXT DEFAULT '',
        signal_code TEXT NOT NULL,
        collector TEXT DEFAULT '',
        value_num REAL,
        value_text TEXT DEFAULT '',
        confidence REAL DEFAULT 1.0,
        evidence_url TEXT DEFAULT '',
        observed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        run_id TEXT DEFAULT ''
    );
CREATE TABLE outbox (
        id TEXT PRIMARY KEY,
        campaign_id TEXT DEFAULT '',
        prospect_id TEXT DEFAULT '',
        conversation_id TEXT DEFAULT '',
        step INTEGER DEFAULT 1,
        kind TEXT DEFAULT 'sequence',
        to_email TEXT DEFAULT '',
        subject TEXT DEFAULT '',
        body TEXT DEFAULT '',
        status TEXT DEFAULT 'pending_review',
        send_at TIMESTAMP,
        sent_at TIMESTAMP,
        provider TEXT DEFAULT '',
        message_id TEXT DEFAULT '',
        thread_ref TEXT DEFAULT '',
        in_reply_to TEXT DEFAULT '',
        error TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    , approved_by TEXT DEFAULT '', mailbox_id TEXT DEFAULT '');
CREATE TABLE phone_blocks (phone TEXT PRIMARY KEY, reason TEXT DEFAULT 'manual',
      source TEXT DEFAULT '', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE processed_replies (
        reply_id TEXT PRIMARY KEY,
        processed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
CREATE TABLE prospects (
        id TEXT PRIMARY KEY,
        company_id TEXT DEFAULT '' REFERENCES companies(id),
        first_name TEXT DEFAULT '',
        last_name TEXT DEFAULT '',
        email TEXT DEFAULT '',
        email_verified INTEGER DEFAULT 0,
        phone TEXT DEFAULT '',
        phone_verified INTEGER DEFAULT 0,
        linkedin_url TEXT DEFAULT '',
        title TEXT DEFAULT '',
        seniority TEXT DEFAULT '',
        department TEXT DEFAULT '',
        source TEXT DEFAULT '',
        source_url TEXT DEFAULT '',
        status TEXT DEFAULT 'new',
        score INTEGER DEFAULT 0,
        personalization_notes TEXT DEFAULT '',
        company TEXT DEFAULT '',
        industry TEXT DEFAULT '',
        company_size TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    , email_status TEXT DEFAULT '', timezone TEXT DEFAULT '', stage TEXT DEFAULT 'new', stage_changed_at TIMESTAMP, lead_source TEXT DEFAULT 'cold_email', deal_value INTEGER DEFAULT 0, next_step TEXT DEFAULT '', deal_notes TEXT DEFAULT '');
CREATE TABLE runs (
        id TEXT PRIMARY KEY,
        stage TEXT DEFAULT '',
        status TEXT DEFAULT 'running',
        provider TEXT DEFAULT '',
        records INTEGER DEFAULT 0,
        cost_usd REAL DEFAULT 0.0,
        params_json TEXT DEFAULT '{}',
        error TEXT DEFAULT '',
        started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        ended_at TIMESTAMP
    );
CREATE TABLE settings (
        key TEXT PRIMARY KEY,
        value TEXT DEFAULT '',
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
CREATE TABLE signal_codes (
        code TEXT PRIMARY KEY,
        label TEXT DEFAULT '',
        description TEXT DEFAULT '',
        category TEXT DEFAULT '',
        value_type TEXT DEFAULT 'text',
        collector TEXT DEFAULT '',
        cost_note TEXT DEFAULT '',
        status TEXT DEFAULT 'proposed',
        confidence_floor REAL DEFAULT 0.0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
CREATE TABLE social_playbooks (key TEXT PRIMARY KEY, active INTEGER DEFAULT 0,
      updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE social_posts (id TEXT PRIMARY KEY, playbook TEXT DEFAULT '',
      platform TEXT NOT NULL, body TEXT NOT NULL, media_note TEXT DEFAULT '',
      status TEXT DEFAULT 'pending_review', drafted_by TEXT DEFAULT 'you', posted_url TEXT DEFAULT '',
      created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, approved_at TIMESTAMP, posted_at TIMESTAMP);
CREATE TABLE stage_events (id TEXT PRIMARY KEY, prospect_id TEXT NOT NULL,
      from_stage TEXT DEFAULT '', to_stage TEXT NOT NULL, changed_by TEXT DEFAULT 'revora',
      reason TEXT DEFAULT '', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE suppressions (id TEXT PRIMARY KEY, kind TEXT NOT NULL,
      value TEXT NOT NULL, reason TEXT DEFAULT 'manual', source TEXT DEFAULT '',
      created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE texts (id TEXT PRIMARY KEY, prospect_id TEXT DEFAULT '',
      phone TEXT NOT NULL, direction TEXT NOT NULL, body TEXT DEFAULT '',
      status TEXT DEFAULT 'pending_review', error TEXT DEFAULT '', provider_sid TEXT DEFAULT '',
      drafted_by TEXT DEFAULT '', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, sent_at TIMESTAMP);
CREATE TABLE usage_events (
        id TEXT PRIMARY KEY,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        agent TEXT DEFAULT '',
        task TEXT DEFAULT '',
        session_id TEXT DEFAULT '',
        request_key TEXT DEFAULT '',
        model TEXT DEFAULT '',
        input_tokens INTEGER DEFAULT 0,
        output_tokens INTEGER DEFAULT 0,
        cache_read_tokens INTEGER DEFAULT 0,
        cache_creation_tokens INTEGER DEFAULT 0,
        cost_usd REAL DEFAULT 0.0,
        duration_ms INTEGER DEFAULT 0,
        num_turns INTEGER DEFAULT 0,
        is_error INTEGER DEFAULT 0,
        source TEXT DEFAULT 'result_json'
    , provider TEXT DEFAULT 'claude');
CREATE TABLE usage_log (
        id TEXT PRIMARY KEY,
        date TEXT UNIQUE,
        claude_calls INTEGER DEFAULT 0,
        usage_percent REAL DEFAULT 0.0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    , codex_calls INTEGER DEFAULT 0);
CREATE INDEX idx_companies_domain ON companies(domain);
CREATE INDEX idx_prospects_company_id ON prospects(company_id);
CREATE INDEX idx_prospects_status ON prospects(status);
CREATE INDEX idx_prospects_email ON prospects(email);
CREATE INDEX idx_campaigns_status ON campaigns(status);
CREATE INDEX idx_conversations_status ON conversations(status);
CREATE INDEX idx_feedback_entity ON feedback(entity_type, entity_id);
CREATE INDEX idx_usage_date ON usage_log(date);
CREATE UNIQUE INDEX uq_prospects_email
        ON prospects(email) WHERE email != '';
CREATE UNIQUE INDEX uq_prospects_linkedin
        ON prospects(linkedin_url) WHERE linkedin_url != '';
CREATE UNIQUE INDEX uq_companies_domain
        ON companies(domain) WHERE domain != '';
CREATE INDEX idx_conversations_campaign_id ON conversations(campaign_id);
CREATE INDEX idx_conversations_prospect_id ON conversations(prospect_id);
CREATE INDEX idx_conversations_intent ON conversations(intent);
CREATE INDEX idx_prospects_name_company
        ON prospects(LOWER(first_name), LOWER(last_name), LOWER(company));
CREATE INDEX idx_prospects_status_updated ON prospects(status, updated_at);
CREATE INDEX idx_actions_created_at ON actions(created_at);
CREATE INDEX idx_usage_events_created ON usage_events(created_at);
CREATE INDEX idx_usage_events_agent ON usage_events(agent);
CREATE INDEX idx_usage_events_session ON usage_events(session_id);
CREATE UNIQUE INDEX uq_usage_events_request
        ON usage_events(request_key) WHERE request_key != '';
CREATE UNIQUE INDEX uq_outbox_campaign_step
        ON outbox(campaign_id, prospect_id, step)
        WHERE campaign_id != '' AND kind = 'sequence';
CREATE INDEX idx_outbox_status_send_at ON outbox(status, send_at);
CREATE INDEX idx_outbox_prospect ON outbox(prospect_id);
CREATE INDEX idx_obs_company ON observations(company_id);
CREATE INDEX idx_obs_signal ON observations(signal_code);
CREATE INDEX idx_obs_company_signal
        ON observations(company_id, signal_code, observed_at);
CREATE INDEX idx_obs_run ON observations(run_id);
CREATE TRIGGER trg_observations_signal_known
    BEFORE INSERT ON observations
    FOR EACH ROW
    WHEN NEW.signal_code NOT IN (SELECT code FROM signal_codes)
    BEGIN
        SELECT RAISE(ABORT, 'unknown signal_code: not in signal_codes vocabulary');
    END;
CREATE INDEX idx_runs_stage_started ON runs(stage, started_at);
CREATE UNIQUE INDEX uq_companies_external
        ON companies(external_id) WHERE external_id != '';
CREATE INDEX idx_usage_events_provider ON usage_events(provider);
CREATE INDEX idx_actions_type_created ON actions(action_type, created_at);
CREATE UNIQUE INDEX uq_suppressions_kind_value ON suppressions(kind, value);
CREATE INDEX idx_outbox_mailbox_sent ON outbox(mailbox_id, status, sent_at);
CREATE INDEX idx_prospects_stage ON prospects(stage);
CREATE INDEX idx_stage_events_prospect ON stage_events(prospect_id, created_at);
CREATE INDEX idx_meetings_prospect ON meetings(prospect_id);
CREATE INDEX idx_events_created ON events(created_at);
CREATE INDEX idx_consents_phone ON consents(phone, channel, created_at);
CREATE INDEX idx_texts_status ON texts(status, created_at);
CREATE INDEX idx_texts_phone ON texts(phone, created_at);
CREATE INDEX idx_agent_requests_time ON agent_requests(created_at);
CREATE INDEX idx_leads_time ON leads(created_at);
CREATE INDEX idx_leads_prospect ON leads(prospect_id);
CREATE UNIQUE INDEX uq_leads_dedup ON leads(dedup_key) WHERE dedup_key != '';
CREATE UNIQUE INDEX uq_mention_watches_term ON mention_watches(term COLLATE NOCASE);
CREATE UNIQUE INDEX uq_mentions_url ON mentions(url);
CREATE INDEX idx_mentions_status ON mentions(status, found_at);
CREATE INDEX idx_social_posts_status ON social_posts(status, created_at);
DELETE FROM "sqlite_sequence";
CREATE TABLE revora_hosted_schema (id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL);
INSERT INTO revora_hosted_schema VALUES (1,23);
COMMIT;