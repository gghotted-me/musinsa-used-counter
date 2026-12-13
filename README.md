# 무신사 유즈드(MUSINSA USED) 상품 급증 알림 모니터

무신사 유즈드 전체 상품 수를 주기적으로 확인해 **상품이 의미 있게 증가했을 때 텔레그램으로 즉시 알림**을 보내는 경량 모니터링 툴입니다.

- **외부 패키지 설치 불필요**: Python 3.10+ 표준 라이브러리만 사용
- **이중 급증 감지**:
  1. 직전 체크 대비 `+N개` 이상 즉시 급증 시 알림
  2. 최근 `60분` 동안 여러 번에 걸쳐 조금씩 누적 `+N개` 이상 증가해도 감지
- **중복 알림 방지**: 알림 후 기준점 자동 리셋 + 쿨다운(기본 30분) 적용
- **최신 상품 미리보기 & 바로가기**: 알림 메시지에 신상품순 최신 등록 상품 3개와 바로가기 링크 포함
- **이력 자동 저장**: `data/history.csv`에 시간대별 상품 수 추이 기록
- **로컬 PC & GitHub Actions 겸용**: PC를 꺼놔도 GitHub Actions로 10분마다 무료 자동 실행

---

## 1. 텔레그램 봇 준비 (약 2분)

### 1) 봇 토큰 발급 (`TELEGRAM_BOT_TOKEN`)
1. 텔레그램에서 `@BotFather` 검색 후 대화 시작
2. `/newbot` 입력 → 봇 이름과 아이디(끝이 `bot`으로 끝나야 함) 설정
3. 발급된 **HTTP API Token** 복사 (예: `123456789:ABCDEF...`)

### 2) 채팅 ID 확인 (`TELEGRAM_CHAT_ID`)
1. 방금 만든 본인 봇을 검색해서 **시작(Start)** 버튼 클릭 후 아무 메시지(예: `안녕`) 전송
2. Windows PowerShell에서 아래 명령어 실행 (`<토큰>` 부분에 위 토큰 입력):
   ```powershell
   Invoke-RestMethod "https://api.telegram.org/bot<토큰>/getUpdates" | ConvertTo-Json -Depth 6
   ```
3. 출력된 JSON 중 `message.chat.id` 숫자 값 복사 (예: `987654321`)

---

## 2. 로컬 실행 방법 (Windows PowerShell)

### 1) 환경변수 파일 생성
```powershell
Copy-Item .env.example .env
```
`.env` 파일을 열어 `TELEGRAM_BOT_TOKEN`과 `TELEGRAM_CHAT_ID`를 입력합니다.

### 2) 텔레그램 테스트 알림 보내기
```powershell
python monitor.py --once --test-notify
```
텔레그램으로 현재 상품 수와 최신 상품 3개가 도착하면 연동 완료입니다.

### 3) 상시 모니터링 실행
```powershell
# 기본값(10분 간격, +50개 이상 증가 시 알림)으로 계속 실행
python monitor.py --loop

# 간격과 임계값을 직접 지정해서 실행 (예: 5분마다, +30개 이상)
python monitor.py --loop --interval 5 --threshold 30
```

> 텔레그램 없이 콘솔에서만 테스트하려면 `--dry-run` 옵션을 붙입니다:
> ```powershell
> python monitor.py --once --dry-run --test-notify
> ```

---

## 3. GitHub Actions로 24시간 무료 자동 실행

PC를 꺼두어도 GitHub 서버가 10분마다 자동 모니터링합니다.

1. 이 폴더를 본인 GitHub 저장소(Public 또는 Private)에 Push합니다.
2. GitHub 저장소 → **Settings** → **Secrets and variables** → **Actions**로 이동합니다.
3. **Secrets** 탭 → **New repository secret**으로 아래 2개를 등록합니다:
   - `TELEGRAM_BOT_TOKEN`: 발급받은 봇 토큰
   - `TELEGRAM_CHAT_ID`: 확인한 채팅 ID
4. (선택) **Variables** 탭에서 임계값 등을 변경할 수 있습니다:
   - `INCREASE_THRESHOLD` (기본값 `50`)
   - `WINDOW_MINUTES` (기본값 `60`)
   - `COOLDOWN_MINUTES` (기본값 `30`)
   - `GENDER_FILTER` (기본값 `A` — `A`: 전체, `M`: 남성, `F`: 여성)
5. 상단 **Actions** 탭 → **Musinsa Used Monitor** → **Run workflow** → `텔레그램 테스트 알림 즉시 전송 여부` 체크 후 실행해 정상 도착을 확인합니다.

> 참고: GitHub Actions는 `actions/cache`로 이전 실행의 상품 수(`data/state.json`)를 유지하므로 별도 커밋이 쌓이지 않으며, 각 실행의 **Summary** 화면에서 현재 상품 수와 변동량을 표로 확인할 수 있습니다.

---

## 4. 웹 대시보드(GitHub Pages) 무료 활성화

시간별 총 상품 수 추이 그래프와 증감 내역을 웹에서 바로 볼 수 있습니다.

1. 저장소가 Private이라면 **Settings → General → Danger Zone → Change repository visibility → Public**으로 전환합니다. (텔레그램 토큰은 Secrets에만 저장되어 있어 안전합니다.)
2. **Settings → Pages → Build and deployment → Source**를 **GitHub Actions**로 선택합니다.
3. 다음 워크플로우가 실행되면 `https://<깃허브아이디>.github.io/<저장소이름>/` 주소에서 10분마다 자동 갱신되는 대시보드를 확인할 수 있습니다.

---

## 5. 주요 설정 항목

| 환경변수 | 기본값 | 설명 |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | (필수) | 텔레그램 봇 API 토큰 |
| `TELEGRAM_CHAT_ID` | (필수) | 알림을 받을 채팅/채널 ID |
| `INCREASE_THRESHOLD` | `50` | 알림을 보낼 최소 증가 상품 수 |
| `WINDOW_MINUTES` | `60` | 누적 증가량을 합산할 시간창(분) |
| `COOLDOWN_MINUTES` | `30` | 알림 발송 후 중복 알림 방지 시간(분) |
| `CHECK_INTERVAL_MINUTES` | `10` | 로컬 `--loop` 모드 확인 주기(분) |
| `CATEGORY_CODE` | `109` | 무신사 유즈드 카테고리 코드 (`109`: 유즈드 전체) |
| `GENDER_FILTER` | `A` | 성별 필터 (`A`: 전체, `M`: 남성, `F`: 여성) |
| `PREVIEW_ITEMS` | `3` | 알림에 표시할 최신 등록 상품 미리보기 개수 |

---

## 6. 테스트 실행

```powershell
python -m unittest discover -s tests -v
```
