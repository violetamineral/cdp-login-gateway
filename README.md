# CDP Login Gateway

Cloudera AI Agent Studio용 사용자별 Impala, Atlas, Ranger 조회 게이트웨이와 MCP입니다. Cloudera의 공식 제품이 아닙니다.

Agent Studio 워크플로에서 질문한 사람을 **CAI 로그인(SSO)으로 자동 확인**하고, 그 사용자의 Ranger 권한으로 Impala를 조회합니다.
사용자는 비밀번호나 토큰을 입력하지 않습니다. 조회 전에 **Atlas에서 테이블과 용어를 먼저 찾고**, 적용된 **Ranger 정책**도 확인할 수 있습니다.

## 동작 구조

```
사용자 (CAI SSO 로그인 상태)
  │ 질문
  ▼
워크플로 앱 + SSO 프록시 (cai/run_app_sso.py)
  │ ① Remote-User 헤더로 사용자 확인
  │ ② 게이트웨이에서 임시 토큰 발급 (/api/issue)
  │ ③ 토큰을 대화 context에 자동 첨부
  ▼
Agent Studio 워크플로 모델 ── MCP (run-server)
                              │ ④ 토큰 + 검색어 또는 SQL
                              ▼
게이트웨이 앱 impala-login (impala_user_mcp.gateway)
  │ ⑤ 서비스 계정으로 접속, impala.doas.user = 질문한 사용자
  ▼
Impala (CDW) ── Ranger 권한은 질문한 사용자 기준

게이트웨이는 Atlas(용어, 테이블, 태그)와 Ranger(정책)도 읽기 전용으로 조회합니다.
질문 순서: Atlas에서 정의와 테이블 찾기 → SQL 작성 → Impala 실행
```

Agent Studio는 접속한 사용자를 MCP에 전달하지 않습니다. 그래서 배포된 워크플로 앱 앞에 작은 프록시를 두어 사용자를 확인합니다.
Agent Studio의 Test 화면은 이 프록시를 거치지 않아 토큰이 없으므로 **배포된 앱에서만** 동작합니다.

## 게이트웨이 화면

게이트웨이 앱을 열면 두 가지를 할 수 있습니다.

### 토큰 시험

CAI에 로그인한 사람이면 누구나 쓸 수 있습니다. **토큰 시험하기**를 누르면 로그인한 계정으로 임시 토큰을 발급해 아래 순서로 확인하고, 끝나면 토큰을 폐기합니다.

비밀값 → 토큰 발급 → 토큰 확인 → Impala 접속(위임) → 데이터베이스 목록 → Atlas → Ranger

토큰 전체는 화면에 보여주지 않습니다. MCP와 워크플로 앱에 저장된 값이 게이트웨이와 같은지는 이 화면에서 확인할 수 없으므로, 배포된 워크플로 앱에서 질문해 확인합니다.

### 설정

CAI 프로젝트의 **Owner**와 **Admin** 권한을 가진 사람에게만 보입니다. 게이트웨이가 CAI에서 직접 확인하므로 따로 등록할 것은 없습니다. 사람을 늘리거나 줄일 때는 프로젝트의 **Collaborators**에서 권한을 `Admin`으로 바꾸거나 되돌립니다. 앱을 재시작하지 않아도 되고, 약 10초 안에 적용됩니다.

Contributor, Operator, Viewer와 CAI에서 권한을 확인할 수 없는 경우에는 설정을 볼 수도 바꿀 수도 없습니다. 프로젝트 소유자가 팀이면 팀원은 자동으로 인정되지 않으니, 각자를 Collaborators에 `Admin`으로 추가하세요.

저장하면 **앱을 재시작하지 않고 바로 적용**됩니다.

- **접속 확인**: 지금 값으로 Impala, Atlas, Ranger에 접속해 봅니다. 값을 바꾼 상태에서는 **저장 전 접속 확인**으로 바뀌고, 저장은 하지 않습니다.
- **저장하고 접속**: 저장한 뒤 그 값으로 바로 접속해 결과를 보여줍니다. 접속에 실패해도 값은 저장됩니다. 이미 발급된 토큰은 그대로 쓸 수 있습니다. Atlas 관련 값을 바꾸면 Atlas 정보를 다시 읽습니다.
- **저장값 지우기**: 화면에서 저장한 값을 지우고 CAI 환경변수나 기본값으로 돌아갑니다.
- **지금 새로 읽기**(토큰 시험 화면): Atlas를 고친 뒤 재시작하지 않고 바로 반영합니다.

값의 우선순위는 **화면에서 저장한 값 → CAI 환경변수 → 기본값**입니다. 화면에서 저장한 항목은 CAI에서 환경변수를 바꿔도 적용되지 않으니, 먼저 저장값을 지우세요.

`GATEWAY_SHARED_SECRET`은 Agent Studio의 MCP와, `SSO_ISSUER_SECRET`은 워크플로 앱과 같은 값이어야 합니다. 화면에서 바꾸면 그쪽도 함께 바꿔야 조회가 됩니다.

저장 위치는 `/home/cdsw/.cdp-login-gateway/settings.json`입니다. `SETTINGS_FILE`로 바꿀 수 있습니다.

## 파일

| 파일 | 역할 |
|---|---|
| `src/impala_user_mcp/mcp_server.py` | Agent Studio가 실행하는 MCP. 인증정보 없이 토큰과 SQL만 전달 |
| `src/impala_user_mcp/gateway.py` | 게이트웨이 API. 토큰 발급, 토큰 → 사용자 확인, 쿼리 실행 |
| `src/impala_user_mcp/settings.py` | 화면에서 바꾸는 설정의 저장, 검사, 적용 |
| `src/impala_user_mcp/project.py` | 설정을 바꿀 수 있는 사람(프로젝트 Owner, Admin) 확인 |
| `src/impala_user_mcp/ui.html` | 게이트웨이 화면 |
| `src/impala_user_mcp/sessions.py` | 토큰 저장소 (메모리, 만료 처리) |
| `src/impala_user_mcp/backends.py` | Impala 접속과 위임(doAs) 실행 |
| `src/impala_user_mcp/catalog.py` | Atlas, Ranger 조회 (읽기 전용, 사용자 권한으로 거름) |
| `src/impala_user_mcp/sql_guard.py` | 읽기 전용 SQL 검사 |
| `cai/launch_gateway.py` | 게이트웨이 앱 시작 스크립트 |
| `cai/launch_workflow_sso.py` | 워크플로 앱 시작 스크립트 (프록시 포함) |
| `cai/run_app_sso.py` | SSO 프록시 본체 |

MCP 도구 (모두 읽기 전용)

| 도구 | 하는 일 |
|---|---|
| `search_catalog` | 업무 용어(동의어 포함)로 Atlas를 검색해 용어의 산식과 조건, 테이블, 컬럼, 태그, 조인 경로를 한 번에 반환. **질문의 첫 단계** |
| `get_table_catalog` | 이미 아는 테이블(최대 5개)의 Atlas 상세 |
| `get_table_lineage` | 테이블의 원천과 사용처 |
| `get_my_access` | 질문한 사용자에게 적용되는 Ranger 정책 (허용, 거부, 마스킹, 행 필터 여부) |
| `execute_query` | Impala SQL 실행. 결과에 오늘 날짜와 지난달 기간(Impala 기준)을 함께 반환 |
| `whoami`, `list_databases`, `get_schema`, `describe_table` | 사용자, 데이터베이스, 테이블, 컬럼 확인 |

## Atlas, Ranger 조회 함수

Atlas와 Ranger를 조회하는 도구는 4개입니다. 모두 읽기 전용이고, 질문한 사용자가 Impala에서 볼 수 있는 테이블과 컬럼만 반환합니다.

| MCP 도구 | 인자 | 게이트웨이 API | 읽는 곳 |
|---|---|---|---|
| `search_catalog` | `session_token`, `keywords`, `database`(선택) | `POST /api/catalog/search` | Atlas |
| `get_table_catalog` | `session_token`, `tables` | `POST /api/catalog/tables` | Atlas |
| `get_table_lineage` | `session_token`, `table` | `POST /api/catalog/lineage` | Atlas |
| `get_my_access` | `session_token`, `table` | `POST /api/catalog/access` | Ranger, Atlas 태그 |

- `session_token`은 SSO 프록시가 대화에 넣어 주는 `ius_`로 시작하는 값입니다.
- 테이블 이름은 `db.table`로 씁니다. `db`를 빼면 `IMPALA_DATABASE`를 사용합니다.
- 결과의 `dates`에는 오늘 날짜와 지난달 기간이 Impala 기준으로 들어 있습니다. 답변의 연도를 추측하지 않게 합니다.

### search_catalog

업무 용어로 정의, 테이블, 조인 경로를 한 번에 찾습니다. 데이터 질문에서 가장 먼저 호출합니다.

```
search_catalog(session_token, keywords="약정금액,고객,지난달", database="my_db")
```

`keywords`는 쉼표로 구분하며 최대 5개, 각 2글자 이상입니다. 이름이나 동의어가 정확히 같은 용어를 먼저 찾고, 없으면 테이블과 컬럼의 이름과 설명에서 찾습니다.

| 결과 항목 | 내용 |
|---|---|
| `definitions` | 일치한 용어의 정의. 산식, 조건, 제외, 기준일을 SQL에 그대로 반영 (최대 8개) |
| `related_terms` | 이름이 비슷한 용어 |
| `tables` | 관련 테이블(최대 5개)과 조인에 필요한 테이블(최대 3개). 설명, 소유자, 태그, 컬럼 포함 |
| `tables[].matched_by` | 찾은 이유. `term:용어`, `text:검색어`, `join`(연결용) |
| `joins` | 테이블을 연결하는 조건(`on`)과 사용 지침(`note`) |
| `more_tables` | 순위에서 밀린 다른 후보 테이블 |

```json
{
  "definitions": [{"term": "약정금액", "definition": "산식: 체결금액 합계\n제외: 취소 건"}],
  "tables": [{"table": "my_db.tb_a", "matched_by": ["term:약정금액"],
              "columns": [{"name": "amt", "type": "bigint", "comment": "체결금액"}]}],
  "joins": [{"on": "my_db.tb_a.x = my_db.tb_b.y", "note": "..."}]
}
```

### get_table_catalog

이미 아는 테이블의 상세 정보를 봅니다. `tables`에 쉼표로 최대 5개까지 넣습니다.

- `tables`: 설명, 소유자, 태그, 용어, 컬럼(이름, 타입, 설명, 태그). 컬럼은 테이블마다 최대 80개
- `in_atlas`: Atlas에 등록된 테이블인지 여부. 등록되지 않았어도 Impala의 컬럼은 반환
- `not_found_or_no_access`: 없거나 권한이 없는 테이블

### get_table_lineage

테이블 하나의 데이터가 어디서 왔고 어디에 쓰이는지 봅니다. 앞뒤로 3단계까지 찾습니다.

- `upstream`: 원천 테이블
- `downstream`: 이 테이블을 사용하는 테이블
- `hidden_no_access`: 사용자가 볼 수 없어 이름을 숨긴 테이블 수

### get_my_access

질문한 사용자에게 적용되는 Ranger 정책을 테이블 하나에 대해 봅니다. 권한 오류나 가려진 값의 이유를 설명할 때 씁니다. 다른 사용자의 권한은 조회할 수 없습니다.

| 결과 항목 | 내용 |
|---|---|
| `visible_in_impala` | Impala에서 이 테이블이 보이는지 |
| `allowed`, `denied` | 허용, 거부된 작업. 일부 컬럼이나 태그에만 적용되면 괄호로 표시 |
| `masked_columns` | 마스킹되는 컬럼과 방식 |
| `row_filter` | 행 필터 적용 여부. 조건식은 보여주지 않음 |
| `conditional` | 조건, 예외, 유효기간이 있는 정책이 있어 실제 결과와 다를 수 있다는 안내 |
| `tag_policies` | 태그 정책을 확인하지 못한 경우의 안내 |

사용자가 직접 지정된 정책뿐 아니라 그룹, 역할, `public` 정책과 태그 정책도 함께 봅니다. 최종 판단은 항상 Impala가 합니다.

### 내부에서 호출하는 API

| 서비스 | API |
|---|---|
| Atlas | `v2/search/basic`, `v2/entity/bulk`, `v2/glossary`, `v2/glossary/{guid}/terms`, `v2/lineage/{guid}` |
| Ranger | `public/v2/api/service/{서비스}/policy`, `xusers/users/userName/{사용자}`, `public/v2/api/roles/user/{사용자}` |

Atlas의 검색 API만 `POST`이고 나머지는 `GET`입니다. Atlas나 Ranger를 변경하는 호출은 없습니다.

### 정보를 새로 읽는 때

| 정보 | 새로 읽는 때 |
|---|---|
| Atlas 테이블, 컬럼, 용어 | 게이트웨이를 시작할 때. 이후에는 `CATALOG_REFRESH_SECONDS`(기본 1시간)가 지난 뒤 첫 조회 때 뒤에서 새로 읽음 |
| 리니지 | 조회할 때마다 |
| 사용자가 볼 수 있는 테이블, 컬럼 | 1분 |
| Ranger 정책, 사용자 그룹과 역할 | 5분 |
| 실제 데이터 | 보관하지 않음. SQL은 매번 Impala에서 실행 |

### 오류

| HTTP | 뜻 |
|---|---|
| 401 | 토큰이 만료되었거나 `GATEWAY_SHARED_SECRET`이 다름 |
| 422 | 검색어나 테이블 이름이 잘못되었거나, Atlas 또는 Ranger가 거부함. 이유는 오류 문구에 표시 |
| 503 | `ATLAS_URL`, `RANGER_URL` 또는 계정이 설정되지 않음. Impala 조회는 계속 동작 |

## 준비물

- Agent Studio가 설치된 CAI 프로젝트 (Agent Studio 3.0.0에서 확인)
- Impala Virtual Warehouse와 그 설정을 볼 수 있는 권한
- 위임이 허용된 LDAP 서비스 계정
- CAI API 키 (애플리케이션 접속 권한 포함)
- `openssl rand -hex 32`로 만든 **서로 다른** 비밀값 2개: `GATEWAY_SHARED_SECRET`, `SSO_ISSUER_SECRET`

비밀값은 Git, 채팅, 문서에 적지 말고 게이트웨이 설정 화면, MCP 설정, 워크플로 앱의 환경변수에만 넣으세요.

## 설치

인터넷이 안 되는 환경이면 [폐쇄망에서 설치하기](#폐쇄망에서-설치하기)를 함께 보세요.

### 1. Impala 위임 확인

CDW → Impala Virtual Warehouse → **Configurations → Impala Coordinator → `flagfile`** 에서 확인합니다.

```
authorized_proxy_user_config=<서비스계정>=<사용자1>,<사용자2>
```

값을 바꾸면 Virtual Warehouse가 재시작될 수 있습니다. 여러 계정은 `;`로 구분합니다.

### 2. 코드 받기

Agent Studio와 **같은 프로젝트**의 터미널에서 실행합니다.

```bash
git clone https://github.com/violetamineral/cdp-login-gateway.git /home/cdsw/mcp
```

다른 경로에 받으면 두 앱에 환경변수 `MCP_HOME`을 추가하세요.

### 3. 게이트웨이 앱 만들기

CAI → Applications → New Application

| 항목 | 값 |
|---|---|
| Name | `CDP Login Gateway` |
| Subdomain | `impala-login` (접속 주소. MCP와 워크플로 앱의 `GATEWAY_URL`에 들어감) |
| Script | `mcp/cai/launch_gateway.py` |
| Runtime | PBJ Workbench, Python 3.10 이상, 1 vCPU / 2 GB |
| Allow Unauthenticated Access | **끄기** |

환경변수는 넣지 않아도 됩니다. 앱이 뜨면 프로젝트의 Owner나 Admin이 앱을 열고 [설정](#설정) 탭에서 아래 값을 넣은 뒤 **저장하고 접속**을 누릅니다. 저장한 값으로 Impala, Atlas, Ranger에 바로 접속해 결과를 보여주고, 앱을 재시작해도 값이 남습니다. 같은 이름의 CAI 환경변수로 넣어도 동작합니다.

| 화면 항목 | 이름 | 값 |
|---|---|---|
| Coordinator 호스트 | `IMPALA_HOST` | Virtual Warehouse의 coordinator 호스트 |
| 기본 데이터베이스 | `IMPALA_DATABASE` | 기본 `default` |
| 서비스 계정 | `IMPALA_SERVICE_USER` | 1번에서 확인한 서비스 계정 |
| 서비스 계정 비밀번호 | `IMPALA_SERVICE_PASSWORD` | 서비스 계정의 LDAP 비밀번호 |
| MCP 공유 비밀값 | `GATEWAY_SHARED_SECRET` | 비밀값 1 (MCP와 같은 값) |
| SSO 발급 비밀값 | `SSO_ISSUER_SECRET` | 비밀값 2 (워크플로 앱과 같은 값) |

비밀번호와 비밀값은 저장한 뒤 다시 볼 수 없습니다. 비밀값 두 개는 MCP와 워크플로 앱에도 넣어야 하므로 비밀번호 관리 도구에 보관하세요. 나머지는 기본값이 있습니다: `IMPALA_PORT`(443), `IMPALA_HTTP_PATH`(cliservice), `SSO_TOKEN_MINUTES`(30), `MAX_ROWS`(1000).

Atlas와 Ranger를 함께 쓰려면 아래도 넣습니다. 비워 두면 Impala 조회만 동작합니다.

| 이름 | 값 |
|---|---|
| `ATLAS_URL` | `https://<Knox 호스트>:8443/gateway/cdp-proxy-api/atlas/api/atlas` |
| `RANGER_URL` | `https://<Knox 호스트>:8443/gateway/cdp-proxy-api/ranger` |
| `CATALOG_USER`, `CATALOG_PASSWORD` | Atlas와 Ranger를 읽을 계정. 비우면 `IMPALA_SERVICE_USER`, `IMPALA_SERVICE_PASSWORD` 사용 |
| `CATALOG_CA_BUNDLE` | Knox 인증서를 발급한 CA 파일 경로. 사설 인증서일 때 필요 |
| `RANGER_SERVICE` | Hive/Impala 정책의 Ranger 서비스 이름 (기본 `cm_hive`) |
| `RANGER_TAG_SERVICE` | 태그 정책의 Ranger 서비스 이름 (기본 `cm_tag`) |
| `CATALOG_REFRESH_SECONDS` | 보관한 Atlas 정보를 새로 읽는 주기 (기본 3600초) |

화면에 없고 CAI 환경변수로만 넣는 선택 항목은 `GLOSSARY_HIDE_LABELS`(용어의 긴 설명에서 에이전트에게 보내지 않을 줄의 이름, 쉼표 구분)입니다.

게이트웨이는 시작할 때 Atlas의 테이블, 컬럼, 용어를 모두 읽어 메모리에 보관하고, 이후 조회는 보관한 정보로 답합니다. 주기가 지난 뒤 첫 조회 때 뒤에서 새로 읽으며, 그 조회는 이전 정보로 답하므로 사용자는 기다리지 않습니다. Atlas 변경을 바로 반영하려면 게이트웨이 화면에서 **지금 새로 읽기**를 누릅니다. 로그에 `atlas loaded tables=...`가 나오면 정상입니다.

Atlas 용어집은 이렇게 적혀 있을 때 가장 잘 동작합니다. 용어에는 관련 컬럼을 연결(assign)하고, 긴 설명에 `동의어: ...`, `산식: ...`, `조인: tb_a.x = tb_b.y`를 한 줄씩 적습니다. `조인`이 적힌 용어로 테이블 사이의 연결 경로를 찾습니다.

Knox를 거치지 않고 직접 연결해도 됩니다. `ATLAS_URL`은 `https://<Atlas 서버>:31443`, `RANGER_URL`은 `https://<Ranger Admin 서버>:6182`로 넣습니다(CDP 기본 TLS 포트). 이때 CAI에서 그 포트로 접속할 수 있어야 하고, 각 서비스가 `CATALOG_USER`의 ID/비밀번호 로그인을 받아야 합니다.

`CATALOG_USER`는 Atlas 읽기 권한과 Ranger 정책, 사용자 조회 권한이 필요합니다. 쓰기 권한은 필요 없습니다.

### 4. MCP 등록

Agent Studio → Tools Catalog → MCP Servers → Register. 이름에는 괄호를 쓸 수 없습니다.

```json
{
  "mcpServers": {
    "Impala Per-User SSO": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/violetamineral/cdp-login-gateway.git@main", "run-server"],
      "env": {
        "GATEWAY_URL": "dummy",
        "GATEWAY_SHARED_SECRET": "dummy",
        "CAI_API_KEY": "dummy"
      }
    }
  }
}
```

등록한 뒤 도구 9개가 보이면 정상입니다.

MCP는 격리된 환경에서 실행되어 로컬 경로(`/home/cdsw/...`)와 프로젝트의 API 키를 볼 수 없습니다.
그래서 Git 주소로 등록하고 `CAI_API_KEY`를 따로 넣습니다.

### 5. 워크플로 만들기

1. **Conversational 켜기, Manager Agent와 Task Planning 끄기**
2. 에이전트를 만들고 4번의 MCP를 연결합니다. Role, Goal, Backstory, Max Iterations(15)는 [docs/agent-prompt.md](docs/agent-prompt.md)의 문구를 넣습니다. Atlas를 먼저 읽고 Impala를 조회하는 순서가 들어 있습니다.
3. Add Tasks에서 대화 Task의 담당 에이전트를 지정합니다.
4. Configure에서 실제 값을 넣습니다: `GATEWAY_URL`(`https://impala-login.<CAI 도메인>`), `GATEWAY_SHARED_SECRET`, `CAI_API_KEY`. 타자로 치면 글자가 빠질 수 있으므로 복사해서 붙여넣습니다.
5. Deploy

### 6. 워크플로 앱에 SSO 프록시 연결

CAI → Applications → `Workflow: <워크플로 이름>` → Settings

- **Script**: `mcp/cai/launch_workflow_sso.py`
- **Allow Unauthenticated Access**: 끄기
- 기존 환경변수는 그대로 두고 아래를 추가합니다.

| 환경변수 | 값 |
|---|---|
| `GATEWAY_URL` | `https://impala-login.<CAI 도메인>` |
| `SSO_ISSUER_SECRET` | 비밀값 2 |

게이트웨이 인증서는 CAI가 제공하는 CA 파일(`REQUESTS_CA_BUNDLE`)로 확인하므로 따로 넣지 않아도 됩니다. 다른 CA 파일을 써야 할 때만 `GATEWAY_CA_BUNDLE`에 경로를 넣습니다.

> **워크플로를 재배포하면 이 앱이 새로 만들어져 6번 설정이 초기화됩니다.** 재배포할 때마다 6번을 다시 하세요.

## 폐쇄망에서 설치하기

인터넷이 되는 PC에서 소스와 패키지를 모두 내려받아 폐쇄망으로 옮깁니다. 위 설치 순서에서 **2, 3, 4번만** 아래 내용으로 바꾸고, 나머지는 그대로 진행하세요.

> Agent Studio 3.0.0은 MCP를 격리된 환경에서 실행하므로 `/home/cdsw/...` 같은 로컬 폴더를 MCP 등록에 쓸 수 없습니다.
> 그래서 내려받은 패키지를 **폐쇄망 안의 웹 서버나 사내 PyPI**에 올려두고 그 주소로 등록합니다.

### A. 인터넷이 되는 PC에서 내려받기

Linux x86_64, 그리고 게이트웨이 앱과 **같은 Python 버전**(예: 3.10)에서 실행합니다.

```bash
git clone https://github.com/violetamineral/cdp-login-gateway.git mcp
cd mcp

# 게이트웨이와 MCP 패키지, 의존 패키지
python3.10 -m pip wheel ".[gateway]" -w wheels
python3.10 -m pip download hatchling -d wheels

# Agent Studio가 다른 Python으로 MCP를 실행할 때 필요한 패키지
for v in 3.10 3.11 3.12 3.13 3.14; do
  python3.10 -m pip download "mcp>=1.9.4,<2" "httpx>=0.27" -d wheels \
    --only-binary=:all: --python-version $v \
    --platform manylinux2014_x86_64 --platform manylinux_2_28_x86_64
done

cd .. && tar czf mcp-offline.tar.gz mcp
```

### B. 폐쇄망에 풀기 (2번 대신)

`mcp-offline.tar.gz`를 CAI 프로젝트의 Files → Upload로 올린 뒤 터미널에서 실행합니다.

```bash
cd /home/cdsw && tar xzf mcp-offline.tar.gz
ls /home/cdsw/mcp/wheels | grep impala_per_user_mcp   # 파일이 보이면 정상
```

### C. 게이트웨이 앱 (3번에 추가)

게이트웨이 앱의 CAI 환경변수에 아래 두 개를 넣으면 인터넷 대신 `wheels` 폴더에서 설치합니다.

| 환경변수 | 값 |
|---|---|
| `PIP_NO_INDEX` | `1` |
| `PIP_FIND_LINKS` | `/home/cdsw/mcp/wheels` |

SSO 프록시(`run_app_sso.py`)는 Python 기본 기능만 쓰므로 따로 설치할 것이 없습니다.

### D. MCP 등록 (4번 대신)

먼저 `wheels` 폴더를 Agent Studio에서 접속할 수 있는 사내 서버에 올립니다. 로그인 없이 열리는 주소여야 합니다. 간단히 확인할 때는 사내 서버에서 이렇게 띄울 수 있습니다.

```bash
python3 -m http.server 8099 --directory /경로/mcp/wheels
```

`<사내서버>`를 실제 주소로 바꿔 등록합니다. 주소 끝의 `/`를 빼지 마세요.

```json
{
  "mcpServers": {
    "Impala Per-User SSO": {
      "command": "uvx",
      "args": ["--no-index", "--find-links", "http://<사내서버>:8099/", "--from", "impala-per-user-mcp==0.4.2", "run-server"],
      "env": {
        "GATEWAY_URL": "dummy",
        "GATEWAY_SHARED_SECRET": "dummy",
        "CAI_API_KEY": "dummy"
      }
    }
  }
}
```

사내 PyPI(Nexus, Artifactory 등)가 있으면 `wheels`의 파일을 모두 올리고 `args`를 이렇게 바꿉니다.

```json
["--default-index", "https://<사내 PyPI>/simple", "--from", "impala-per-user-mcp==0.4.2", "run-server"]
```

MCP를 실행할 때마다 이 서버에서 패키지를 받을 수 있으므로 서버를 계속 켜 두세요.

### E. 등록 전에 확인

CAI 터미널에서 실행해 `Starting Impala Per-User MCP Server`가 나오면 정상입니다. `Ctrl+C`로 끕니다.

```bash
# 내려받은 패키지가 모두 있는지
uvx --offline --no-index --find-links /home/cdsw/mcp/wheels --from impala-per-user-mcp==0.4.2 run-server

# 사내 서버에서 받아지는지
uvx --no-cache --no-index --find-links http://<사내서버>:8099/ --from impala-per-user-mcp==0.4.2 run-server
```

| 증상 | 해결 |
|---|---|
| `No solution found` 또는 `no wheels with a matching Python` | 오류에 나온 Python 버전을 A의 `for` 목록에 넣고 다시 내려받기 |
| Python을 내려받으려다 실패 | MCP `env`에 `"UV_PYTHON_DOWNLOADS": "never"`를 추가해 설치된 Python만 사용 |
| 사내 서버 인증서 오류 | MCP `env`에 `"SSL_CERT_FILE": "/etc/ssl/certs/ca-certificates.crt"` 추가 |
| 게이트웨이 앱이 `pip install`에서 실패 | A를 게이트웨이 앱과 같은 Python 버전에서 다시 실행 |

소스를 수정했다면 `pyproject.toml`의 버전을 올리고 A부터 다시 한 뒤, 등록 내용의 `0.4.2`도 새 버전으로 바꾸세요.

## 확인

먼저 게이트웨이 앱을 열어 **토큰 시험하기**를 누릅니다. 모두 정상이면 게이트웨이 설정은 끝난 것입니다.

배포된 워크플로 앱에서 `지금 접속한 사용자와 데이터베이스 목록을 알려줘`라고 질문합니다.
서로 다른 계정으로 질문해 사용자 이름과 보이는 데이터가 달라지면 정상입니다.

Atlas와 Ranger는 이렇게 확인합니다.

- 용어집에 있는 지표로 질문합니다. 실행 기록에 `search_catalog`가 먼저, `execute_query`가 나중에 나오면 정상입니다.
- `<테이블> 테이블에 대한 내 권한과 마스킹 여부를 알려줘`라고 질문합니다. `get_my_access` 결과가 나오면 정상입니다.

게이트웨이 앱의 Container Logs에는 다음과 같이 남습니다.

```
sso token issued user=<사용자>
query ok user=<사용자> rows=... sql=...
atlas loaded tables=... columns=... terms=...
catalog search ok user=<사용자> ...
```

## 0.3.x에서 올리기

1. `/home/cdsw/mcp`의 코드를 새 버전으로 바꿉니다.
2. 게이트웨이 앱을 재시작합니다. 기존 환경변수는 그대로 두면 됩니다. 0.4.0에서 넣은 `ADMIN_USERS`는 더 이상 쓰지 않으니 지워도 됩니다.
3. 앱을 열어 **토큰 시험하기**를 누릅니다.

MCP와 워크플로는 바꿀 것이 없습니다. 저장소 이름이 `cloudera-impala-mcp`에서 바뀌었지만 예전 주소도 GitHub가 연결해 줍니다. MCP를 새로 등록할 때는 새 주소를 쓰세요.

## 0.2.0에서 올리기

순서가 중요합니다. MCP를 `@main`으로 등록했다면 main에 반영하는 순간 새 도구가 보일 수 있으므로 **게이트웨이를 먼저** 올립니다.

1. `/home/cdsw/mcp`의 코드를 새 버전으로 바꾸고, `impala-login` 앱에 Atlas, Ranger 환경변수를 추가한 뒤 재시작합니다.
2. 저장소의 main에 반영하고, Agent Studio의 MCP 상세에서 **Actions → Edit MCP Server → Save**를 눌러 도구가 9개인지 확인합니다. 이미 에이전트에 연결된 MCP는 갱신되지 않으므로, 새로 추가하고 기존 것을 지웁니다.
3. 에이전트 문구를 바꾸고 재배포한 뒤, 설치 6번을 다시 합니다.

## 문제 해결

| 증상 | 원인과 해결 |
|---|---|
| `gateway returned HTTP 302` | MCP에 `CAI_API_KEY`가 없거나 잘못됨 |
| 도구 호출이 끝나지 않고 멈춤 | `GATEWAY_URL`에 오타가 있어 없는 서버에 접속 중. 주소를 다시 붙여넣기 |
| `gateway returned HTTP 401 (no content-type)` | `CAI_API_KEY`가 틀렸거나 만료됨 |
| `Request URL is missing an 'http://'` | `GATEWAY_URL`에 `https://`가 없거나 `dummy`가 그대로 남음 |
| `Distribution not found at: file:///home/cdsw/...` | MCP를 로컬 경로로 등록함. Git 주소로 등록 |
| 에이전트가 토큰이 없다고 답함 | Test 화면에서 실행했거나, 재배포로 6번 설정이 초기화됨 |
| `사용자 토큰 발급 실패: gateway HTTP 401 / 503` | 두 앱의 `SSO_ISSUER_SECRET`이 다르거나, 없거나, `GATEWAY_SHARED_SECRET`과 같음 |
| `IMPALA_SERVICE_USER / ... are not set` | 게이트웨이 설정 화면에 서비스 계정이나 비밀번호가 없음 |
| `Impala rejected the gateway service account` | 서비스 계정의 LDAP ID 또는 비밀번호 오류 |
| `Impala delegation is not active` | `authorized_proxy_user_config`에 서비스 계정이나 사용자가 없음 |
| `ATLAS_URL` / `RANGER_URL` is not configured | 게이트웨이 설정 화면에 주소가 없음. Impala 조회는 계속 동작 |
| `Atlas refused the gateway account (HTTP 302 / 401 / 403)` | `CATALOG_USER` 비밀번호 오류, 권한 부족, 또는 `cdp-proxy-api`가 아닌 SSO용 주소 |
| `Atlas is not reachable (ConnectError)` | 게이트웨이에서 Knox로 가는 DNS, 방화벽, 또는 인증서(`CATALOG_CA_BUNDLE`) |
| `Ranger service '...' was not found` | `RANGER_SERVICE` 또는 `RANGER_TAG_SERVICE` 이름이 다름 |
| 게이트웨이 화면에 **설정**이 보이지 않음 | 로그인한 사용자가 프로젝트의 Owner나 Admin이 아님. **Collaborators**에서 권한 확인 |
| `CAI에서 프로젝트 권한을 확인하지 못했습니다` | 앱을 실행한 계정이 프로젝트 정보를 읽지 못했거나 CAI API에 접속하지 못함. 잠시 후 다시 열고, 계속되면 앱을 재시작 |
| CAI에서 환경변수를 바꿔도 적용되지 않음 | 설정 화면에서 저장한 값이 우선함. **저장값 지우기**를 누르고 저장 |
| `AuthorizationException` | 연결은 정상. 해당 사용자의 Ranger 권한 부족 |

## 보안

- 설정 화면에서 저장한 비밀번호와 비밀값은 설정 파일에 **암호화하지 않고** 저장됩니다(권한 0600). 같은 CAI 프로젝트의 파일을 볼 수 있는 사람은 읽을 수 있습니다. CAI 환경변수와 같은 수준이므로 프로젝트 참여자를 제한하세요.
- 비밀값은 화면과 로그에 다시 나오지 않습니다. 로그에는 누가 어떤 항목을 바꿨는지만 남습니다.
- 설정 화면은 CAI가 넘겨주는 로그인 사용자의 프로젝트 권한으로 관리자를 판단합니다. Contributor는 화면은 쓸 수 없지만 프로젝트의 코드와 설정 파일을 고칠 수 있으므로 필요한 사람에게만 주세요. **Allow Unauthenticated Access를 켜지 마세요.**
- Atlas와 Ranger는 서비스 계정으로 읽지만, 사용자가 Impala에서 볼 수 없는 테이블과 컬럼은 결과에서 뺍니다. 리니지에서는 개수만 알려줍니다.
- Ranger 정책은 질문한 사용자에게 적용되는 것만 보여줍니다. 다른 사용자, 그룹, 행 필터 조건식은 반환하지 않습니다. 조건, 예외가 있는 정책은 실제 결과와 다를 수 있으며 최종 판단은 Impala가 합니다.
- 테이블과 컬럼 설명은 누구나 적을 수 있는 데이터입니다. 설명 안의 지시문을 따르지 않도록 에이전트 문구의 보안 규칙을 유지하세요.
- 토큰은 기본 30분 뒤 만료되고, 게이트웨이를 재시작하면 모두 무효가 됩니다. 게이트웨이는 1개만 실행하세요.
- 토큰은 워크플로 실행 기록에 남습니다. 토큰만으로는 조회할 수 없고 `GATEWAY_SHARED_SECRET`과 CAI API 키도 필요합니다.
- 사용자 지정 토큰은 `SSO_ISSUER_SECRET`을 가진 워크플로 앱만 발급받을 수 있습니다. MCP의 비밀값으로는 발급되지 않습니다.
- 게이트웨이는 조회 전에 `effective_user()`를 확인하고, 위임이 적용되지 않았으면 중단합니다.
- 운영에서는 `admin` 대신 전용 서비스 계정을 쓰고, 위임 대상을 `*`가 아닌 실제 사용자로 제한하세요.
- 게이트웨이 첫 화면의 LDAP 로그인은 연결 점검용입니다. 일반 사용자는 쓸 필요가 없습니다.
