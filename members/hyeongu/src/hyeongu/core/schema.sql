-- 실행 하나에 한 줄. 지금 상태만 담는다.
CREATE TABLE IF NOT EXISTS runs (
    run_id     uuid PRIMARY KEY,            -- LangGraph thread_id로도 쓴다
    event_id   text NOT NULL UNIQUE,        -- 밖에서 들어온 이벤트 ID. 두 번 오면 막는다 (T4)
    meeting_id text NOT NULL,
    status     text NOT NULL CHECK (status IN (
        'RECEIVED', 'VALIDATED', 'PLANNED', 'WAITING_APPROVAL', 'EXECUTING', 'SUCCEEDED',
        'REJECTED', 'FAILED', 'COMPENSATING', 'COMPENSATED', 'MANUAL_REQUIRED'
    )),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- 승인할 수 있는 사람의 Slack 사용자 ID (T5)
ALTER TABLE runs ADD COLUMN IF NOT EXISTS approver_id text;

-- 여러 회의를 묶는 프로젝트. 단발성 회의에는 없다.
CREATE TABLE IF NOT EXISTS projects (
    project_id uuid PRIMARY KEY,
    name       text NOT NULL,
    created_by text NOT NULL,               -- Slack 사용자 ID
    created_at timestamptz NOT NULL DEFAULT now()
);

-- 프로젝트 채널의 Slack ID. 아직 만들지 않았으면 비어 있다
ALTER TABLE projects ADD COLUMN IF NOT EXISTS slack_channel_id text;

-- 종료한 프로젝트. 회의 등록 목록에서 빠지고, 이름은 다시 쓸 수 있다
ALTER TABLE projects ADD COLUMN IF NOT EXISTS ended_at timestamptz;
ALTER TABLE projects DROP CONSTRAINT IF EXISTS projects_name_key;
CREATE UNIQUE INDEX IF NOT EXISTS projects_active_name ON projects (name) WHERE ended_at IS NULL;

CREATE TABLE IF NOT EXISTS project_members (
    project_id    uuid NOT NULL REFERENCES projects,
    name          text NOT NULL,
    position      text NOT NULL DEFAULT '', -- 직위
    slack_user_id text,                     -- 연결한 사람만 멘션할 수 있다
    sort_order    integer NOT NULL,
    PRIMARY KEY (project_id, name)
);

-- Slack 입력창으로 올린 회의. 평가셋 회의는 여기 없다.
CREATE TABLE IF NOT EXISTS meetings (
    meeting_id  text PRIMARY KEY,           -- slack-<입력창 ID>. runs.event_id로도 쓴다 (T4)
    project_id  uuid REFERENCES projects,
    title       text NOT NULL,
    held_on     date NOT NULL,
    attendees   jsonb NOT NULL,             -- [{name, position}]. 올릴 때의 값을 복사해 둔다
    decider     text,                       -- 결정권자 이름. 회의마다 다르고 없을 수 있다
    file_id     text NOT NULL,              -- Slack 파일 ID
    transcript  text,                       -- 파일을 읽은 뒤에 채운다
    uploaded_by text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- 녹음에서 나눈 화자와 붙인 이름 [{label, name, quote, lines}]. 대본을 올렸으면 비어 있다
ALTER TABLE meetings ADD COLUMN IF NOT EXISTS speakers jsonb NOT NULL DEFAULT '[]';

-- 목소리를 기억하지 않기로 한 사람
ALTER TABLE project_members ADD COLUMN IF NOT EXISTS voice_off boolean NOT NULL DEFAULT false;

-- 회의에서 만든 목소리 특징. 녹음은 없다. 승인하면 이름이 붙고, 이름이 있는 것만 비교에 쓴다
CREATE TABLE IF NOT EXISTS speaker_voices (
    meeting_id text NOT NULL REFERENCES meetings,
    label      text NOT NULL,               -- 화자A. meetings.speakers의 label
    project_id uuid NOT NULL REFERENCES projects,
    name       text,                        -- 승인자가 확인한 참여자. 승인 전이면 비어 있다
    model      text NOT NULL,               -- 모델이 다르면 비교할 수 없다
    vector     double precision[] NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (meeting_id, label)
);

-- 일어난 일을 순서대로 쌓는다. 추가만 한다.
CREATE TABLE IF NOT EXISTS audit_logs (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    created_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
    run_id      uuid REFERENCES runs,       -- 없는 실행에 대한 요청이면 비어 있다
    event_id    text,
    action      text NOT NULL,              -- received, node, approval, error ...
    node        text,
    from_status text,
    to_status   text,
    actor       text,                       -- 승인자
    attempt     integer,
    duration_ms integer,
    error       text,
    detail      jsonb NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS audit_logs_run_id_idx ON audit_logs (run_id, id);

-- 외부 서비스에 만드는 것 하나에 한 줄. 요청을 보내기 전에 먼저 적는다.
CREATE TABLE IF NOT EXISTS external_items (
    service     text NOT NULL,              -- notion, calendar, slack, drive
    item_key    text NOT NULL,              -- 실행 ID:번호. 외부 서비스에도 적어 두고 조회에 쓴다
    run_id      uuid NOT NULL REFERENCES runs,
    status      text NOT NULL DEFAULT '예정' CHECK (status IN ('예정', '생성됨', '되돌림')),
    external_id text,                       -- 외부 서비스가 준 ID
    payload     jsonb NOT NULL,             -- 우리가 쓴 값. 되돌리기 전에 지금 값과 비교한다
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (service, item_key),
    CHECK (status = '예정' OR external_id IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS external_items_run_id_idx ON external_items (run_id);

-- 등록한 할 일의 지금 상태. Notion과 Slack 메시지는 여기에 맞춰 고친다.
CREATE TABLE IF NOT EXISTS tasks (
    run_id     uuid NOT NULL REFERENCES runs,
    number     integer NOT NULL,            -- external_items의 item_key와 같은 번호
    title      text NOT NULL,
    owner      text,
    user_id    text,                        -- 담당자의 Slack 사용자 ID. 연결하지 않았으면 비어 있다
    due        date,
    status     text NOT NULL DEFAULT '시작 전'
        CHECK (status IN ('시작 전', '진행 중', '완료', '보류', '취소')),
    version    integer NOT NULL DEFAULT 1,
    changed_by text,                        -- 마지막으로 바꾼 Slack 사용자
    warning    text,                        -- 외부 서비스에 반영하지 못한 이유
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, number)
);

-- 마지막 변경이 다음 회의의 승인으로 됐으면 그 회의의 실행 ID (D33)
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS changed_run uuid;

-- 처음 상태의 이름이 `할 일`이던 때 만든 테이블을 고친다
DO $$ BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'tasks'::regclass AND conname = 'tasks_status_check'
          AND pg_get_constraintdef(oid) LIKE '%할 일%'
    ) THEN
        ALTER TABLE tasks DROP CONSTRAINT tasks_status_check;
        UPDATE tasks SET status = '시작 전' WHERE status = '할 일';
        ALTER TABLE tasks ALTER COLUMN status SET DEFAULT '시작 전';
        ALTER TABLE tasks ADD CONSTRAINT tasks_status_check
            CHECK (status IN ('시작 전', '진행 중', '완료', '보류', '취소'));
    END IF;
END $$;

CREATE OR REPLACE FUNCTION forbid_audit_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit_logs는 추가만 할 수 있습니다';
END $$;

CREATE OR REPLACE TRIGGER audit_logs_append_only
    BEFORE UPDATE OR DELETE OR TRUNCATE ON audit_logs
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_audit_change();
