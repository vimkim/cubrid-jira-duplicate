# CBRD 중복 이슈 검사기

새 이슈를 등록하기 전에, 이미 등록된 CUBRID JIRA 이슈에서 중복·관련 후보를 찾는다.
`cubrid-jira-dup candidate-find`는 후보를 순위대로 제안하고, 최종 판정은 출력을 읽는 사람이나 LLM이 맡는다.

<p>
  <picture>
    <source media="(max-width: 600px)" srcset="./assets/readme/workflow-mobile.svg">
    <img src="./assets/readme/workflow.svg" width="100%" alt="초안이나 CBRD 이슈 키를 입력하면, 로컬 BM25와 다국어 임베딩 검색을 결합해 기존 CBRD 후보를 순위대로 제안한다. 중복 여부는 사람이나 LLM이 판정한다.">
  </picture>
</p>

[동작 방식](#동작-방식) · [후보 찾기](#후보-찾기) · [에이전트 skill 설치](#에이전트-skill-설치) · [평가 결과](#평가-결과) · [검색 방식](#검색-방식) · [상세 사용법](docs/usage.md)

## 동작 방식

<p>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/how-it-works-story-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/how-it-works-story-light.svg">
    <img src="./assets/readme/how-it-works-story-light.svg" width="100%" alt="상시 데몬 없이 실행 시점 증분 동기화, 로컬 SQLite와 ONNX 임베딩, 5채널 가중 RRF 검색을 거쳐 후보를 제안하는 전체 동작 흐름">
  </picture>
</p>

백그라운드에서 상시로 도는 데몬이나 크론은 없으며, `candidate-find`나 `sweep`을 호출할 때마다 직전 `synced_at - 10분` 이후 변경된 이슈·댓글만(`updated >= ...`) 익명 REST API로 증분 동기화한다(`--no-sync`로 생략 가능). 매일 자동 검사가 필요하면 외부 cron이나 systemd 타이머에서 `cubrid-jira-dup sweep`을 호출해 저장된 `sweep_checkpoint` 기준으로 이어서 검사할 수 있다.

## 검색 결과 예시

```bash
cubrid-jira-dup candidate-find CBRD-27944 --no-sync -k 3
```

로컬 인덱스에서 실행한 결과의 후보와 공통 식별자를 발췌했다. 이 순위는 중복 판정을 뜻하지 않는다.

| 순위 | 후보 | 질의와 공통인 식별자 일부 |
| --- | --- | --- |
| 1 | [CBRD-27945](https://jira.cubrid.org/browse/CBRD-27945) | `oos_file.cpp` |
| 2 | [CBRD-27925](https://jira.cubrid.org/browse/CBRD-27925) | `pending_deletes`, `oos_file.cpp` |
| 3 | [CBRD-27872](https://jira.cubrid.org/browse/CBRD-27872) | `pending_deletes`, `swept_this_boot` |

실제 출력에는 제목, URL, 유형, 상태, resolution, 생성 시각, `fix_versions`·`parent_key`·`components`와 다섯 채널 순위(`lexical`, `semantic`, `title`, `title_semantic`, `stack`)를 포함한 검색 신호가 실린다. 기본 후보는 20개이며 `-k`로 1~50개를 요청한다. `--json`은 같은 결과를 JSON 문서 하나로 출력한다. `--no-recency`를 붙이면 생성 시각 근접도 가산점을 끈다.

## 평가 결과

recall@10은 정답으로 연결된 이슈가 상위 10개 후보에 드는 비율이다. 중복 판정의 정확도를 뜻하지 않는다.

| 구간 | 정답 쌍 | recall@10 | recall@20 |
| --- | ---: | ---: | ---: |
| 평가용(test) 전체 | 103 | **0.825** | 0.835 |
| 평가용 중 2026년 생성 질의 | 35 | **0.800** | 0.829 |
| 조정용(dev)까지 합친 전체 | 202 | 0.782 | 0.812 |

2026-11-09 고정 스냅샷의 결과다. 이슈 키와 이슈 번호를 담은 식별자를 가리고, 질의보다 먼저 생성된 이슈만 검색했다.
평가용 두 구간은 기준인 0.8 이상을 충족한다. 다만 2026년 구간은 35쌍 중 28쌍으로 기준에 걸려 있다. 조정용까지 합치면 0.8에 못 미친다.

구현 단계에서 평가용 결과를 본 뒤 내린 결정도 있어, 완전히 독립적인 최종 평가로 보기는 어렵다. [비교 조건·방식 선택·한계](docs/candidate-search.md)와 [전체 평가 표](docs/usage.md#검색-방식)를 함께 참고한다.

## 후보 찾기

Python 3.12 이상, [uv](https://docs.astral.sh/uv/), [just](https://github.com/casey/just)가 필요하다.

```bash
git clone https://github.com/vimkim/cubrid-jira-duplicate.git
cd cubrid-jira-duplicate
just install
cubrid-jira-dup candidate-find CBRD-27944
```

`just install`은 `uv tool install --reinstall .`로 CLI를 설치한다. 첫 검색은 공개 CBRD 이슈 전체를 받아 로컬 인덱스를 만들고, 약 470 MB의 임베딩 모델을 내려받는다. 개발 서버의 기존 측정에서는 모델 다운로드를 제외하고 13분 31초가 걸렸다. 이후에는 바뀐 이슈와 글만 갱신한다. [첫 실행의 측정 조건](docs/usage.md#첫-실행)을 확인한다.

### 초안이나 제목으로 검색

초안 파일은 코드 블록(` ``` `, `~~~`) 밖의 첫 번째 `# ` 줄을 제목으로, 나머지를 본문으로 쓴다. 이슈 키 대신 JIRA browse URL을 그대로 넘겨도 키를 추출한다.

```bash
cubrid-jira-dup candidate-find draft.md
cubrid-jira-dup candidate-find https://jira.cubrid.org/browse/CBRD-27944
cubrid-jira-dup candidate-find --title "loaddb가 느리다" < body.txt
cubrid-jira-dup candidate-find draft.md --no-recency --json > candidates.json
```

`draft.md`나 `body.txt`는 검색할 이슈 내용으로 준비한다. 파일, 이슈 키(또는 browse URL), `--title` 중 한 가지 입력만 준다. 기존 이슈 키로 검색하면 그 이슈 자신은 후보에서 뺀다.

### 사후 검사 (`sweep`)

새로 등록된 이슈를 구간 `[--since, --until)` 단위로 일괄 검사하려면 `sweep`을 실행한다.

```bash
cubrid-jira-dup sweep --since "2026-11-28 00:00" --json > sweep.json
cubrid-jira-dup sweep --out sweep.txt   # 두 번째 실행부터는 저장된 체크포인트부터 이어서 검사
```

같은 구간에 생성된 신규 이슈끼리도 서로 비교하며, 무방향 쌍(`pair_id`)으로 중복 보고를 억제한다. 동기화와 검색이 모두 완료된 경우에만 체크포인트가 앞으로 이동한다.

### 로컬 피드백 기록과 회귀 검사 (`feedback`)

초안 단계에서 중복을 잡아 등록을 접었거나 사후에 누락·오탐이 판명된 사례는 공개 저장소가 아닌 로컬 인덱스 디렉터리(`feedback.jsonl`)에 비공개로 저장해 회귀 테스트셋으로 쓸 수 있다.

```bash
cubrid-jira-dup feedback add draft.md --match CBRD-27945 --verdict duplicate --rank 1
cubrid-jira-dup feedback list
cubrid-jira-dup eval feedback --strict
```

### 결과를 읽을 때

- 후보의 URL과 제목, 검색 신호를 읽고 중복·관련 여부를 판단한다. 후보가 0개여도 중복이 없다고 보장하지 않는다.
- 종료 코드 `0`은 요청한 검색이 완료되었다는 뜻이다. `2`는 입력·인덱스·임베딩 오류나 불완전한 동기화를 뜻한다. 동기화 오류가 있어도 기존 인덱스로 찾은 후보가 나올 수 있다.
- `--no-sync`는 JIRA 동기화를 건너뛴다. 인덱스를 미리 만들거나 갱신하려면 `cubrid-jira-dup sync`를 실행한다.

[입력 한도·JSON 스키마·종료 코드](docs/usage.md#입력-세-가지), [인덱스 위치](docs/usage.md#인덱스와-모델-위치), [스레드 설정](docs/usage.md#스레드)은 상세 사용법에 있다.

## 에이전트 skill 설치

CLI를 설치했다면 [cubrid-jira-dup skill](skills/cubrid-jira-dup/SKILL.md)을 에이전트에 추가한다. 에이전트는 후보 검색을 실행하고, 기존 이슈의 본문과 댓글을 읽어 중복·관련 여부를 판단한다.

[skills CLI](https://github.com/vercel-labs/skills#install-a-skill)를 쓰려면 Node.js 22.20 이상이 필요하다.

```bash
npx skills add vimkim/cubrid-jira-duplicate --skill cubrid-jira-dup -g
```

설치 화면에서 사용할 에이전트를 선택한다. `-g`는 여러 프로젝트에서 쓸 수 있도록 사용자 범위에 설치한다. 현재 프로젝트에서만 쓰려면 `-g`를 뺀다. skill 설치는 CLI를 설치하지 않으므로 앞의 [CLI 설치](#후보-찾기)를 먼저 마친다.

Node.js 없이 설치하려면 이 저장소의 `skills/cubrid-jira-dup` 폴더를 에이전트가 읽는 skill 디렉터리에 복사한다. `SKILL.md`만으로 동작하며 다른 skill은 필요하지 않다.

새 에이전트 세션에서 다음처럼 요청한다.

```text
cubrid-jira-dup skill로 draft.md와 중복되거나 관련된 CBRD 이슈를 찾아줘.
후보 본문을 비교하고, 이슈 링크와 판단 근거를 알려줘.
```

`draft.md` 대신 `CBRD-27944`처럼 기존 이슈 키를 줄 수도 있다. 이 skill은 공개 JIRA를 읽고 결과를 보고한다. 이슈 등록·수정은 별도로 요청한다.

## 검색 방식

SQLite 인덱스 하나에 이슈 본문, 댓글, 제목과 벡터를 저장한다. GPU나 별도 검색 서버 없이 CPU에서 다섯 검색 순위를 결합한다.

| 채널 | 찾는 단서 | 가중치 |
| --- | --- | ---: |
| Lexical | 질의 텍스트와 본문·댓글의 BM25 | 2 |
| Semantic | 질의 텍스트와 본문·댓글의 다국어 임베딩 유사도 | 1 |
| Title | 제목끼리의 BM25 | 1 |
| Title semantic | 제목끼리의 다국어 임베딩 유사도 | 1 |
| Stack | 콜 스택 상위 함수 두 개의 BM25 | 4 |

채널별 상위 200개를 가중 RRF로 합친 뒤, 생성 시각이 가까운 이슈에 작은 가산점을 더한다. 임베딩 모델은 `intfloat/multilingual-e5-small`이다. [점수식·시간 기준·평가 재실행](docs/usage.md#검색-방식)은 상세 사용법에 있다.

일반 검색은 질의보다 나중에 생성된 이슈도 후보로 낸다. 이슈 키 입력의 생성 시각은 근접도 점수의 기준으로 쓴다. 평가에서는 질의 이전의 이슈와 댓글만 비교한다.

## 현재 한계

- 두 제목 중 한쪽에만 한글이 있는 32쌍의 recall@10은 0.469다. 임베딩 입력은 앞 4,000자로 자르고, 모델은 최대 512 토큰을 처리한다.
- 일반 증분 동기화는 비공개·삭제된 이슈를 알아채지 못한다. `sync --prune`은 전체 키 목록만 가볍게 대조해 빠진 이슈를 지우고, `sync --full`은 전체를 다시 받아 갱신한다.
- 이슈 작성 시 자동 차단 hook은 두지 않고, `cubrid-jira-issue-write` 스킬의 5단계에서 `cubrid-jira-dup` 검사를 실행해 보고하도록 연결했다.

이 도구는 공개 JIRA를 익명으로 읽는다. JIRA에 링크·댓글·라벨을 쓰거나 등록을 막지 않으며, 초안을 외부 추론 서비스로 보내지 않는다. 임베딩은 로컬에서 계산한다.

## 문서와 개발

| 문서 | 내용 |
| --- | --- |
| [상세 사용법](docs/usage.md) | 입력·옵션, `sweep`, 인덱스, 성능 측정 기록, 평가·근거 재계산 명령 |
| [요구사항](docs/requirements.md) | 지원 범위, 평가 방법, 합격 기준과 결정 기록 |
| [근거 측정](docs/evidence.md) | 정답 쌍, JQL 기준선, 이슈 생성 시각·언어·생성량 |
| [후보 검색 방식 비교](docs/candidate-search.md) | 검색 엔진·리랭커 비교와 선택 이유, recall의 한계 |
| [검색 품질 개선 실험](docs/experiments/2026-11-28-retrieval-improvements.md) | 2026-11-28 신규 holdout·Gold v2 기반 다섯 가지 레버 통제 실험 |
| [요구사항 리뷰](docs/reviews/requirements-review.md) | 독립 리뷰 17건과 근거 |

```bash
just setup   # 개발 환경 준비
just check   # ruff와 pytest. 네트워크나 모델 다운로드 없이 실행
```

코드는 `src/cbrd_dup/`에 있다. [모듈 구성과 공개 데이터](docs/usage.md#개발)는 상세 사용법에 정리했다. 관련 이슈는 [CBRD-27978](https://jira.cubrid.org/browse/CBRD-27978)이다.

[이슈 작성 브리프](docs/issue-brief.md)와 `docs/briefs/`, `docs/reviews/`, `docs/jira/`의 날짜별 기록은 당시의 `scripts/` 경로를 그대로 인용한다.
