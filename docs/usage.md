# 상세 사용법과 측정 기록

[README로 돌아가기](../README.md) · [입력](#입력-세-가지) · [첫 실행](#첫-실행) · [검색 방식](#검색-방식) · [평가](#평가-다시-돌리기)

README에서 옮긴 옵션, 인덱스 설정, 검색 방식과 기존 측정 기록이다. 수치는 2026-11-09의 기록이며 이번 문서 개편에서 다시 측정하지 않았다.

## 하는 일과 하지 않는 일

`candidate-find`는 다음을 한다.

- JIRA 공개 REST API를 로그인 없이 HTTPS로 읽어 로컬 인덱스를 갱신한다.
- 후보 이슈를 기본 20개, `-k`로 1-50개까지 순위대로 낸다.
- 후보마다 키, URL, 제목, 유형, 상태, resolution, 생성 시각, `fix_versions`, `parent_key`, `components`, 그리고 그 후보를 올린 신호를 싣는다. 신호는 채널별 순위(`lexical`, `semantic`, `title`, `title_semantic`, `stack`), 질의 시각보다 며칠 먼저 생성되었는지(나중이면 음수), 질의와 함께 나오는 식별자와 오류 코드다.
- `sweep`으로 지정한 생성 시각 구간(`[--since, --until)`)의 신규 이슈를 일괄 검사해 무방향 쌍(`pair_id`) 보고서를 만들고 체크포인트를 관리한다.

`candidate-find`는 다음을 하지 않는다.

- 후보가 중복인지, 관련 이슈인지 판정하지 않는다.
- JIRA에 쓰지 않는다. 링크, 댓글, 라벨을 달지 않고 등록을 막지 않는다.
- 초안을 외부 서비스로 보내지 않는다. 임베딩 모델은 로컬에서 돈다.

## 입력 세 가지

입력은 한 번에 하나만 준다. 둘을 함께 주거나 하나도 주지 않으면 검색하기 전에 코드 2로 끝난다. 초안 파일 전체나 표준 입력의 본문이 200,000자를 넘어도 검색하기 전에 코드 2로 끝난다(요구사항 FR-11). 한도는 `--max-chars`로 바꾼다.

```bash
# 초안 Markdown. 코드 블록(``` / ~~~) 밖의 첫 번째 `# ` 줄이 제목이고 나머지가 본문이다.
cubrid-jira-dup candidate-find draft.md

# 기존 이슈 키나 JIRA browse URL. 대소문자를 가리지 않고, 그 이슈 자신은 후보에서 뺀다.
cubrid-jira-dup candidate-find CBRD-27516
cubrid-jira-dup candidate-find https://jira.cubrid.org/browse/CBRD-27516

# 제목은 인자로, 본문은 표준 입력으로 준다.
cubrid-jira-dup candidate-find --title "loaddb가 느리다" < body.txt
```

`--json`을 붙이면 표준 출력에 JSON 문서 하나만 쓴다. 진행 상황과 진단은 표준 오류로 간다. 스키마 이름은 `cubrid-jira-dup/candidates/1`이고, `timings_ms`에는 모델 로딩 시간(`model_load`)과 임베딩 추론 시간(`embed`)이 분리되어 기록된다. `--no-recency`를 주면 생성 시각 근접도 가산점을 끄고 순수 관련도 순위만 쓴다. 없는 CBRD 키는 임베딩 모델을 올리기 전에 즉시 실패한다.

```bash
cubrid-jira-dup candidate-find draft.md --json > candidates.json
```

종료 코드는 두 가지다.

| 코드 | 뜻 |
|---|---|
| 0 | 요청한 동기화와 검색이 끝났다. 후보가 0개여도 0이다. |
| 2 | 입력이 잘못되었거나 인덱스가 없거나 임베딩에 실패했다. 동기화가 실패하거나 불완전해 사용 가능한 인덱스로 검색한 경우에도 2이며, 이때는 후보를 출력할 수 있다. |

`--no-sync`를 붙이면 JIRA에 묻지 않고 지금 인덱스로만 검색한다. 임베딩이 남아 있으면 로컬 인덱스를 갱신하며, 모델 파일이 없으면 내려받을 수 있다.

## 사후 검사 (`sweep`)

`cubrid-jira-dup sweep`은 구간 `[since, until)`에 새로 생성된 모든 CBRD 이슈를 질의 이슈로 삼아 일괄 검사한다(요구사항 FR-7). 모델을 한 번만 올려 배치 전체를 처리하며, 같은 구간에 생성된 이슈끼리도 서로 비교한다.

```bash
# 첫 실행은 --since 필수(YYYY-MM-DD, YYYY-MM-DD HH:MM, 또는 ISO-8601; 시간대 생략 시 +0900)
cubrid-jira-dup sweep --since "2026-11-28 00:00" --json --out sweep.json

# 이후 실행은 직전 완료 체크포인트부터 실행 시각(--until 생략 시)까지 검사
cubrid-jira-dup sweep --out sweep.txt
```

- `--dry-run`은 체크포인트(`sweep_checkpoint`), 보고 이력(`sweep_reported`), 재시도 대기열(`sweep_retry`)을 바꾸지 않는다.
- `--no-sync`, `--no-recency`, `-k`, `--threads`, `--index-dir`를 지원한다. `--no-sync`이거나 동기화·랭킹 오류가 있으면 체크포인트는 전진하지 않으며 종료 코드 `2`로 끝난다.
- JSON 스키마는 `cubrid-jira-dup/sweep/1`이다. 쌍은 작은 키 번호를 앞에 둔 무방향 `pair_id`로 한 번만 기록하며, 이미 보고된 `pair_id`는 다음 실행에서 억제된다.

## 첫 실행과 동기화

인덱스가 없으면 `candidate-find`가 먼저 CBRD 이슈 전체를 받고, 본문과 댓글과 제목을 모두 임베딩한다. 이때 임베딩 모델 `intfloat/multilingual-e5-small`(약 470 MB)을 한 번 내려받는다. 그다음부터는 바뀐 이슈만 받고, 글이 바뀐 행만 다시 임베딩한다. 검색 응답에 댓글이 잘린(`comment.total > returned`) 이슈는 개별 댓글 API를 이어 받아 채운다.

2026-11-09에 개발 서버(논리 CPU 80개 중 0-39번, 다른 작업과 공유)에서 `cubrid-jira-dup sync --threads 16`으로 처음부터 만든 측정값이다. 모델은 이미 받아 둔 상태였다.

- 이슈 7,976건을 받아 색인하는 데 39.6초가 걸렸다.
- 본문, 댓글, 제목 37,443개를 임베딩하는 데 771초가 걸렸다.
- 전체 13분 31초, 최대 메모리 1.6 GB였다. 한 번에 32개씩 임베딩하던 이전 버전은 3.2 GB였다. 가장 긴 글(512 토큰) 32개를 한 묶음으로 돌릴 때 onnxruntime 버퍼가 커진 탓이라, 지금은 8개씩 돌린다. 이렇게 해도 속도는 같았다.

그 뒤 `candidate-find CBRD-27944 --json`은 새 프로세스에서 3.4-3.8초(경과 4.2-4.6초, 사용자 CPU 3.8-4.3초)에 끝났다. 바뀐 이슈를 묻는 동기화가 약 0.4초, 인덱스를 읽는 데 0.2초, 모델을 올리고 질의를 임베딩하는 데 2.6-3.1초, 검색이 0.1-0.2초다. 모델을 올린 프로세스 안에서 질의를 이어서 돌리면 질의 임베딩이 중앙값 0.34초, 다섯 채널 검색과 결합이 중앙값 0.06초(p95 0.13초)다. 채널별로는 lexical BM25가 중앙값 46 ms(p95 112 ms), title과 stack BM25가 약 1 ms다.

인덱스를 미리 만들거나 갱신하려면 `cubrid-jira-dup sync`를 실행한다. `sync --prune`은 전체 본문을 다시 받지 않고 공개 키 목록만 대조해 삭제·비공개 전환된 이슈를 로컬 인덱스에서 지운다(`--full`과 함께 주면 `--full`이 전체 재구축을 수행한다). `sync`도 동기화가 불완전하거나 임베딩·DB 잠금 오류가 나면 코드 `2`로 끝난다.

## 인덱스와 모델 위치

인덱스 디렉터리는 `--index-dir`로 정한다. 주지 않으면 `$CUBRID_JIRA_DUP_HOME`을 쓰고, 그것도 없으면 `~/.cache/cubrid-jira-dup`(`$XDG_CACHE_HOME`이 있으면 그 아래)을 쓴다. 디렉터리에는 다음이 있다.

- `index.db`. 이슈, 검색 행과 벡터, 단어별 posting 목록, 동기화·`sweep` 상태를 담은 SQLite 파일 하나(WAL 모드 및 `busy_timeout = 30000` 적용).
- `models/`. 내려받은 임베딩 모델.
- `feedback.jsonl`. `cubrid-jira-dup feedback add`로 저장한 비공개 로컬 피드백 사례(선택).

`sync`, `candidate-find`, `sweep`은 이제 인덱스 디렉터리에 `raw/` 캐시 파일을 쌓지 않는다(원문 응답 캐시는 `measure` 명령만 `--data-dir` 아래 `raw/`에 저장한다). 예전 버전이 남긴 `~/.cache/cubrid-jira-dup/raw/`가 있다면 직접 지워도 무방하다.

위 측정에서 `index.db`는 198 MB, `models/`는 465 MB였다. `index.db` 가운데 posting 목록은 행 쪽이 46 MB, 제목 쪽이 1.4 MB다.

## 스레드

새 이슈 글을 임베딩할 때는 기본으로 논리 CPU의 절반을 쓴다. `--threads N`으로 바꾼다. `candidate-find`와 `sync`, `eval candidates` 모두 이 옵션을 받는다. `candidate-find`가 질의 하나를 임베딩할 때는 `--threads`와 4 중 작은 값을 쓴다. 짧은 글 하나는 스레드를 늘려도 거의 빨라지지 않고 CPU 시간만 는다. 동기화로 새로 생긴 글이 32개 이하이면 그 글도 질의와 같은 모델로 임베딩한다. 모델을 하나 더 올리는 데 약 2초가 들기 때문이다.

```bash
cubrid-jira-dup sync --threads 4
```

numpy의 OpenBLAS는 스레드 1개로 돈다. 그대로 두면 import할 때 CPU마다 스레드를 띄워 헛돌린다. 바꾸려면 `OPENBLAS_NUM_THREADS`를 설정한다.

2026-11-09에 개발 서버(논리 CPU 80개 중 0-39번)에서 `candidate-find CBRD-27756 --no-sync --json`을 세 번씩 잰 값이다. 바꾸기 전에는 질의 임베딩에 스레드 40개를 썼고 OpenBLAS 스레드 수도 제한하지 않았다.

| | 사용자 CPU | 경과 시간 |
|---|---|---|
| 바꾸기 전 | 42.3-48.2초 | 7.6-7.9초 |
| 바꾼 뒤 | 3.5-3.7초 | 3.5-3.6초 |

## 검색 방식

일반 `candidate-find`는 인덱스에 있는 이슈와 댓글을 검색하며, 질의보다 나중에 생성된 이슈도 후보로 낸다. 질의 시각 이전의 이슈와 댓글만 검색하는 제한은 평가에 적용한다. 이슈의 점수는 그 이슈에서 가장 잘 맞는 행(본문 또는 댓글 하나)의 점수다.

| 채널 | 순위 기준 | 가중치 |
|---|---|---|
| lexical | 질의 제목과 본문 전체의 BM25 | 2 |
| semantic | 질의 텍스트와 각 행의 e5-small 코사인 유사도 | 1 |
| title | 질의 제목과 이슈 제목의 BM25 | 1 |
| title semantic | 질의 제목과 이슈 제목의 e5-small 코사인 유사도 | 1 |
| stack | 질의의 콜 스택 상위 함수 두 개의 BM25. 스택이 없으면 쓰지 않는다 | 4 |

임베딩 입력은 앞 4,000자로 자르고, 모델은 최대 512 토큰을 처리한다.

채널마다 상위 200개를 가중 RRF(k = 10)로 합치고, 질의 시각 가까이에 생성된 이슈에 작은 가산점을 더한다. 점수가 같으면 키 번호가 작은 이슈가 앞선다. 이 조합은 정답 쌍의 조정용(dev) 절반에서 골랐다.

출력 신호에는 `lexical`, `semantic`, `title`, `title_semantic`, `stack` 채널의 순위가 모두 포함된다.

질의 시각은 초안과 `--title` 입력이면 지금이다. 이슈 키 입력이면 그 이슈의 생성 시각이고, 그보다 조금 먼저 생성된 이슈와 조금 나중에 생성된 이슈가 똑같이 가깝다. JSON의 `query.time`이 질의 시각이고, `query.time_reference`가 그 기준(`now` 또는 `issue created`)이다. 평가는 질의보다 먼저 생성된 이슈만 검색하므로 이 규칙과 무관하다.

BM25는 방식을 고를 때 쓴 bm25s의 Lucene 식(k1 1.5, b 0.75)을 그대로 계산한다. `index.db`에는 단어마다 그 단어가 나오는 행 번호와 횟수가 posting 목록으로 들어 있다. 검색은 질의 단어마다 목록 하나를 읽어 numpy로 더한다. 질의에 두 번 나온 단어는 두 번 센다. 문서 수, 문서 빈도, 평균 길이는 인덱스 전체에서 구하므로 질의 시각에 따라 바뀌지 않는다. 동기화는 바뀐 이슈의 posting만 이슈와 같은 트랜잭션에서 고친다. `sync --full`은 posting을 처음부터 다시 만든다. 고정 스냅샷의 정답 질의 160개에서 lexical, title, stack 채널의 상위 200개 이슈는 bm25s로 계산한 것과 모두 같았다.

2026-11-09에 고정한 스냅샷(이슈 7,968건, 정답 쌍 중 연결 후보가 먼저 생성된 202쌍)에서 `--mask identifiers`로 잰 값이다. 같은 날 그 뒤에 동기화한 인덱스(7,975건, 7,976건)에서도 표의 모든 값이 같았다.

| 구간 | 쌍 | recall@10 | recall@20 |
|---|---|---|---|
| 평가용(test) 전체 | 103 | 0.825 | 0.835 |
| 평가용 중 2026년 생성 질의 | 35 | 0.800 | 0.829 |
| 조정용(dev) 전체 | 99 | 0.737 | 0.788 |
| 전체 | 202 | 0.782 | 0.812 |
| 두 제목 중 한쪽에만 한글 | 32 | 0.469 | 0.531 |

합격 기준은 평가용 recall@10이 전체와 2026년 생성 질의 모두 0.8 이상이다(요구사항 7.4). 둘 다 기준을 충족한다. 다만 2026년 생성 질의는 35쌍 중 28쌍으로 기준선에 딱 걸려 있고, Wilson 95% 구간은 0.641-0.900이다.

## 평가 다시 돌리기

```bash
cubrid-jira-dup sync --index-dir data/index
cubrid-jira-dup eval candidates --index-dir data/index --method hybrid
cubrid-jira-dup eval candidates --index-dir data/index --gold data/gold-pairs-v2.jsonl --errors
```

`--gold`로 다른 정답 쌍 파일을 고를 수 있고, `--errors`를 붙이면 `rank > 10` 미적중 쌍의 채널별 순위 오류 분석 표를 함께 출력한다. `--method bm25`는 lexical 채널만 쓰는 기준선이다. 평가 질의는 질의 이슈의 제목과 설명만 쓰고, 질의 이슈보다 먼저 생성된 이슈와 그 시각 이전에 쓰거나 고친 댓글만 검색한다(요구사항 7.2). 질의 텍스트의 `CBRD-<숫자>` 키와 `cbrd_27516`, `db25833`처럼 이슈 번호를 담은 식별자는 가린다. 초안이 원본을 이미 알면 검색할 필요가 없기 때문이다. `--mask keys`는 `CBRD-<숫자>`만 가린다. `candidate-find`는 아무것도 가리지 않는다.

### 로컬 피드백 기록과 회귀 검증 (`feedback`)

초안 검사에서 중복을 찾아 등록을 접은 사례(`duplicate`), 사후에 발견된 누락(`missed`), 관련(`related`), 오탐(`unrelated`) 사례는 인덱스 디렉터리 아래 `feedback.jsonl`에 로컬 비공개로 보관하고 회귀 검증에 쓸 수 있다.

```bash
cubrid-jira-dup feedback add draft.md --match CBRD-27945 --verdict duplicate --rank 1 --note "등록 전 차단"
cubrid-jira-dup feedback add --title "loaddb 느림" --match CBRD-27516 --verdict missed < body.txt
cubrid-jira-dup feedback list
cubrid-jira-dup feedback remove <entry-id>
cubrid-jira-dup eval feedback --strict --out feedback-eval.json
```

`eval feedback`은 각 사례의 `recorded_at` 이전 이슈만 검색하고 `identifiers` 마스킹을 적용해, `duplicate` 사례가 상위 10위 안에 유지되는지(`--strict` 시 이탈이 있으면 종료 코드 `1`)와 `missed` 회복률·`unrelated` 오탐 수를 보고한다.

## 수치 다시 계산하기

모든 명령은 공개 REST API를 로그인 없이 읽는다. 저장소 루트에서 실행한다.

```bash
just sync
cubrid-jira-dup measure corpus
cubrid-jira-dup measure gold
cubrid-jira-dup measure gold-v2
cubrid-jira-dup measure probe
cubrid-jira-dup measure baseline
cubrid-jira-dup measure gold-stats
cubrid-jira-dup measure volume --now "2026-11-06 17:34"
```

설치하지 않고 `uv run cubrid-jira-dup measure ...`로도 실행할 수 있다. 모든 `measure` 명령은 `--data-dir`(기본값 `./data`)을 받고, 네트워크를 쓰는 명령은 `--refresh`도 받는다.

응답 원문은 `data/raw/`에 캐시되고 git은 이 디렉터리를 무시한다. 캐시가 없으면 명령이 JIRA에서 다시 받으므로, 결과가 문서의 값과 조금 다를 수 있다. 최신 값으로 다시 재려면 `--refresh`를 붙인다. `measure corpus`의 `created >= -30d` 같은 구간은 요청한 날 기준이라, 캐시가 있으면 처음 잰 날의 값이 나온다.

## 개발

```bash
just setup   # uv sync
just check   # ruff check와 pytest. 테스트는 네트워크를 쓰지 않고 모델도 내려받지 않는다
just sync    # 설치된 cubrid-jira-dup을 현재 소스로 갱신한다(just install과 같다)
```

코드는 `src/cbrd_dup/`에 있다.

- `jira.py`는 JIRA 접근(익명 조회, 요청 간격, 재시도, 원문 캐시)을 모두 맡는다.
- `corpus.py`는 이슈 타입과 검색 행을 정의하고 동기화를 한다. `index.py`는 `index.db`를 읽고 쓴다.
- `embed.py`는 e5-small 임베딩을 맡는다. 테스트는 가짜 임베더를 넣는다.
- `search.py`는 검색 방식, `find.py`는 `candidate-find`, `sweep.py`는 `sweep`(FR-7 사후 검사), `feedback.py`는 로컬 피드백 저장·회귀 평가, `evaluate.py`는 recall 평가다.
- `measure/`에는 근거 측정 명령이 있다.

## 데이터

- `data/gold-pairs.jsonl`. `resolution = Duplicate`로 닫힌 CBRD 이슈에서 뽑은 312쌍(2026-11-06 기준).
- `data/gold-pairs-v2.jsonl`. `resolution = Duplicate` 외에 다른 해결 상태·미해결 이슈의 `Duplicate` 링크까지 포함한 440쌍(2026-11-28 기준).
- `data/baseline-results.jsonl`. 현재 JQL 검색으로 정답 쌍을 찾은 결과.

두 파일의 내용은 모두 공개 JIRA 이슈에서 왔다.
