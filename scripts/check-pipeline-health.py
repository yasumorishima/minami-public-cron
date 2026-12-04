#!/usr/bin/env python3
"""member パイプライン (member-request / sync-roles) のワークフロー実行を監視する。
直近の run が失敗していれば private repo に追跡 issue を作成し GAS 経由で admin にメール通知。
sync-roles のような cron 定期実行は「一定時間走っていない (liveness)」も検出する。
復旧 (問題解消) を検出したら対応する監視 issue を自動 close する。
南高では日次メッセージ (今日のひとこと) が実際に作られているかも見る (check_daily_message)。
health-check.yml から hourly に呼ばれる。"""
import os
import json
import datetime
import time
import urllib.request
import urllib.error

OWNER = "yasumorishima"
PUB_REPO = "minami-public-cron"
PRIV_REPO = "minami-baseball-ob"
APP_NAME = "minami-baseball-ob-bot"
WORKFLOWS = ["member-request.yml", "sync-roles.yml"]
BAD = {"failure", "cancelled", "timed_out", "startup_failure"}
MAX_AGE_SEC = 93600
# cron 定期実行ワークフローの liveness しきい値 (秒)。直近 run がこれより古ければ「停止」とみなす。
# member-request は申請時しか走らない event-driven なので対象外。
# GitHub は定期実行を実際は 1 日 3〜5 回しか届けない（2026-11-04〜09 実測: 間隔 中央 6h・最大 10.4h）。
# RPi5 からの 30 分おき起動は 2026-11-10 にやめたので、stall 判定は 14h で誤検知を避ける
LIVENESS = {"sync-roles.yml": 50400}
# ランナー未割当 (0 ステップ) を GitHub 側起因として通知抑制してよい上限 (秒)。
# これを過ぎても復旧していなければ、原因が何であれ知らせるべきなので抑制しない。
# (GitHub 障害が継続中なら actions_component_degraded 側が引き続き抑制する)
SUPPRESS_NEVER_STARTED_MAX_AGE_SEC = 21600

PROBE_TOKEN = os.environ["PROBE_TOKEN"]
APP_TOKEN = os.environ["APP_TOKEN"]
GAS_URL = os.environ.get("GAS_WEBHOOK_URL", "")
GAS_SECRET = os.environ.get("GAS_WEBHOOK_SECRET", "")
FORCE_TEST = os.environ.get("HEALTHCHECK_FORCE_TEST", "") == "1"
UA = "minami-health-check/1.0"


def gh(path, token, method="GET", payload=None):
    headers = {
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": UA,
    }
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request("https://api.github.com" + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
        return json.loads(raw) if raw else {}


def now():
    return datetime.datetime.now(datetime.timezone.utc)


def age_sec(ts):
    t = datetime.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    return (now() - t).total_seconds()


def title_for(wf):
    return "🚨 [監視] " + wf + " のワークフロー実行が失敗しています"


def open_monitor_issues():
    out = {}
    page = 1
    while True:
        items = gh("/repos/%s/%s/issues?state=open&per_page=100&page=%d" % (OWNER, PRIV_REPO, page), APP_TOKEN)
        if not items:
            break
        for it in items:
            if "pull_request" in it:
                continue
            out[it.get("title", "")] = it.get("number")
        if len(items) < 100:
            break
        page = page + 1
    return out


def superseded_in_queue(run):
    """concurrency の順番待ち中に後続 run と入れ替わった cancelled なら True。
    job が 1 つも作られていない = 何も実行していないので異常ではない
    (2026-10-22: ランナー待ちで前の run が 1 時間詰まり、待っていた run が cancelled になってメールが飛んだ)。
    job 一覧を取れなければ False (= 従来どおり異常として扱う)。
    これが続いて本当に何も走らなくなった場合は liveness が検出する。"""
    if run.get("conclusion") != "cancelled":
        return False
    try:
        data = gh("/repos/%s/%s/actions/runs/%s/jobs?per_page=1" % (OWNER, PUB_REPO, run.get("id")), PROBE_TOKEN)
    except Exception as e:
        print("  ::warning::job 一覧の取得失敗 (%s) — cancelled を異常として扱います" % e)
        return False
    return data.get("total_count", 1) == 0 and not data.get("jobs")


def zero_job_failure(run, ok_shas):
    """ジョブが 1 本も作られないまま failure で終わり、同じ commit の run が成功している (= workflow ファイルは
    正しい) なら True (= GitHub 側の障害)。2026-11-09 18:10Z に sync-roles がこれで落ち、30 分後の回で回復
    したのに Issue とメールが飛んだ。
    ⚠️ workflow ファイルの書き損じ (YAML の誤り) も「failure・ジョブ 0 本」になる (npb-prediction run
    37744243411)。その commit では成功が 1 回も無いので ok_shas で区別し、すぐ知らせる。
    job 一覧を取れなければ False (= 従来どおり異常として扱う)。"""
    if run.get("conclusion") != "failure" or run.get("head_sha") not in ok_shas:
        return False
    try:
        data = gh("/repos/%s/%s/actions/runs/%s/jobs?per_page=1" % (OWNER, PUB_REPO, run.get("id")), PROBE_TOKEN)
    except Exception as e:
        print("  ::warning::job 一覧の取得失敗 (%s) — failure を異常として扱います" % e)
        return False
    return data.get("total_count", 1) == 0 and not data.get("jobs")


def latest_completed_run(wf):
    data = gh("/repos/%s/%s/actions/workflows/%s/runs?per_page=10" % (OWNER, PUB_REPO, wf), PROBE_TOKEN)
    runs = data.get("workflow_runs", [])
    ok_shas = {r.get("head_sha") for r in runs if r.get("conclusion") == "success"}
    newest = None
    for run in runs:
        if run.get("status") != "completed":
            continue
        if newest is None:
            newest = run
        if superseded_in_queue(run):
            print("%s: run %s は順番待ち中に後続と入れ替わった cancelled (job なし) のため飛ばします" % (wf, run.get("id")))
            continue
        # 定期実行で見回る workflow だけ: 次の回で取り戻せるので、GitHub 側でジョブが作られなかった失敗は飛ばす。
        # 止まり続ければ liveness が知らせる。member-request は取り戻す仕組みが無いので飛ばさない。
        if wf in LIVENESS and zero_job_failure(run, ok_shas):
            print("%s: run %s はジョブが 1 本も作られずに失敗した (GitHub 側) ため飛ばします" % (wf, run.get("id")))
            continue
        return run
    # 直近 10 回がすべて飛ばす対象なら、何も走っていないのと同じ = 最新の回をそのまま判定に回す
    return newest


def send_email(subject, issue_url):
    if not (GAS_URL and GAS_SECRET):
        print("  GAS 未設定: メール skip")
        return False
    payload = {"secret": GAS_SECRET, "category": "🚨 監視アラート (ワークフロー異常)", "subject": subject, "issueUrl": issue_url}
    try:
        req = urllib.request.Request(GAS_URL, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json", "User-Agent": UA}, method="POST")
        with urllib.request.urlopen(req, timeout=30) as r:
            print("  メール送信 HTTP %s" % r.status)
        return True
    except Exception as e:
        print("  ::warning::メール送信失敗: %s" % e)
        return False


_ACTIONS_STATUS = {}


def actions_component_degraded():
    """GitHub Status の Actions コンポーネントが operational でなければ True。
    取得できなければ False (= 抑制しない)。監視を握り潰す方向へは倒さない。"""
    if "v" in _ACTIONS_STATUS:
        return _ACTIONS_STATUS["v"]
    val = False
    try:
        req = urllib.request.Request("https://www.githubstatus.com/api/v2/components.json", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=20) as r:
            comps = json.loads(r.read()).get("components", [])
        for c in comps:
            if c.get("name") == "Actions":
                status = c.get("status", "")
                print("  githubstatus: Actions=%s" % status)
                val = status != "operational"
                break
    except Exception as e:
        print("  ::warning::githubstatus 取得失敗 (%s) — 抑制せず通常判定します" % e)
        val = False
    _ACTIONS_STATUS["v"] = val
    return val


def run_never_started(run_id):
    """run 内の job が 1 ステップも実行していなければ True (= ランナー未割当)。
    権限 / secret / コードの不備による失敗は必ず steps >= 1 になるため本物の異常は抑制されない。"""
    try:
        data = gh("/repos/%s/%s/actions/runs/%s/jobs?per_page=100" % (OWNER, PUB_REPO, run_id), PROBE_TOKEN)
    except Exception as e:
        print("  ::warning::job 一覧の取得失敗 (%s) — 抑制せず通常判定します" % e)
        return False
    jobs = data.get("jobs", [])
    if not jobs:
        return False
    for j in jobs:
        if len(j.get("steps") or []) > 0:
            return False
    print("  run %s: 全 job が 0 ステップ (ランナー未割当)" % run_id)
    return True


def infra_outage(st):
    """GitHub 側インフラ起因と判断できるなら True。

    失敗している場合、抑制の必須条件は「1 ステップも実行していない (= ランナー未割当)」。
    権限不足 / secret drift / Supabase 障害 / スクリプト例外は必ず steps >= 1 になるため、
    GitHub 障害の最中でも本物の異常は握り潰さない。
    cron がそもそも起動せず liveness だけが立つケースは失敗 run が無いので status で判断する。
    """
    if st.get("conclusion") in BAD:
        if not run_never_started(st["id"]):
            return False
        if st.get("age", 0) <= SUPPRESS_NEVER_STARTED_MAX_AGE_SEC:
            return True
    return actions_component_degraded()


def detect_problem(wf, st):
    """問題があれば説明文字列を返す。健全なら None。"""
    if st["conclusion"] in BAD and st["age"] <= MAX_AGE_SEC:
        return "直近の実行が %s で終了しました" % st["conclusion"]
    if wf in LIVENESS and st["age"] > LIVENESS[wf]:
        return "直近の実行が約 %.1f 時間前で、定期実行 (cron) が停止した可能性があります" % (st["age"] / 3600.0)
    return None


# ---------------------------------------------------------------------------
# 日次メッセージ (今日のひとこと) が実際に作られているかの監視 (2026-12-05)
# 2026-12-02 12:00 JST から 12/04 07:09 まで API が 502 を返し 6 回分作られなかったが、
# daily-message.yml は通常の失敗を warning で済ませ、最後の 30 分の回は GitHub が配信しなかったため
# run は一度も赤くならず誰にも届かなかった。workflow の成否ではなく daily_messages の行の有無で判定する。
# 南高だけで使う。ファニーズには日次メッセージが無いので workflow 側で DAILY_MESSAGE_CHECK=0 にする。
# ---------------------------------------------------------------------------
DAILY_MESSAGE_CHECK = os.environ.get("DAILY_MESSAGE_CHECK", "") == "1"
# 判定する時刻を過去に置く試験用 (ISO 8601・タイムゾーン付き)。指定時は判定を表示するだけで Issue/メールは触らない
DAILY_MESSAGE_AS_OF = os.environ.get("DAILY_MESSAGE_AS_OF", "").strip()
JST = datetime.timezone(datetime.timedelta(hours=9))
# daily-message の API と同じ枠 (JST): 06-12 朝 / 12-18 昼 / 18-24 夜。00-06 は作らない
DAILY_SLOTS = (("morning", 6, 12), ("noon", 12, 18), ("night", 18, 24))
DAILY_SLOT_LABELS = {"morning": "朝", "noon": "昼", "night": "夜"}
# 枠が閉じても作られていない回がこの数だけ続いたら知らせる (1 回だけの欠けは次の回で取り戻せるので知らせない)
DAILY_MISSING_ALERT = 2
DAILY_TITLE = "🚨 [監視] 日次メッセージ（今日のひとこと）が作られていません"


def daily_slot_windows(now_jst, days=3):
    """now_jst を含む直近 days 日の枠を古い順に返す: [(date 'YYYY-MM-DD', slot, start, end), ...]"""
    out = []
    for back in range(days - 1, -1, -1):
        day = (now_jst - datetime.timedelta(days=back)).date()
        for slot, h0, h1 in DAILY_SLOTS:
            start = datetime.datetime(day.year, day.month, day.day, h0, tzinfo=JST)
            out.append((day.isoformat(), slot, start, start + datetime.timedelta(hours=h1 - h0)))
    return out


def judge_daily(now_jst, present):
    """present = 作られている (date, slot) の集合。
    いま開いている枠が既に作られていれば健全。そうでなければ、閉じた枠を新しい順にたどって
    作られていない回が DAILY_MISSING_ALERT 回以上続いていれば問題。
    戻り値 (problem, missing): problem は説明文 (健全なら None)、missing は連続して欠けた枠 (新しい順)。"""
    windows = daily_slot_windows(now_jst)
    for d, slot, start, end in windows:
        if start <= now_jst < end and (d, slot) in present:
            return None, []
    missing = []
    for d, slot, start, end in reversed([w for w in windows if w[3] <= now_jst]):
        if (d, slot) in present:
            break
        missing.append((d, slot))
    if len(missing) >= DAILY_MISSING_ALERT:
        names = "、".join("%s %s" % (d, DAILY_SLOT_LABELS[s]) for d, s in missing)
        return "枠が閉じても作られていない回が %d 回続いています（%s）" % (len(missing), names), missing
    return None, missing


def fetch_daily_present(oldest_date, as_of_utc):
    """daily_messages から oldest_date 以降の (date, slot) を読む。as_of_utc より後に作られた行は無いものとして扱う。
    戻り値 (present, error)。一過性 (5xx・通信断・応答の形の崩れ) で 3 回とも読めなければ (None, None) = 今回は判定しない。
    鍵が無い・4xx のように引き直しても変わらない失敗は (None, 説明) = 検査できない状態として知らせる
    (黙って判定をやめ続けると、表の改名や権限の消失で監視が永久に効かなくなる)。"""
    url = os.environ.get("SUPABASE_URL", "").rstrip("/")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
    if not (url and key):
        return None, "SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY が設定されていないため検査できません"
    req_url = "%s/rest/v1/daily_messages?select=date,slot,created_at&date=gte.%s&order=date.asc" % (url, oldest_date)
    headers = {"apikey": key, "Authorization": "Bearer " + key, "Accept": "application/json", "User-Agent": UA}
    for attempt in (1, 2, 3):
        try:
            req = urllib.request.Request(req_url, headers=headers)
            with urllib.request.urlopen(req, timeout=30) as r:
                rows = json.loads(r.read())
            present = set()
            for row in rows:
                created = row.get("created_at") or ""
                try:
                    created_at = datetime.datetime.fromisoformat(created.replace("Z", "+00:00"))
                except ValueError:
                    created_at = None
                if created_at is not None and created_at > as_of_utc:
                    continue
                present.add((row.get("date"), row.get("slot")))
            return present, None
        except urllib.error.HTTPError as e:
            # 鍵の誤りなど 4xx は引き直しても変わらない
            print("  ::warning::日次メッセージ: daily_messages の読み取りが HTTP %s (attempt %d)" % (e.code, attempt))
            if e.code < 500:
                return None, "daily_messages の読み取りが HTTP %s で失敗するため検査できません" % e.code
        except Exception as e:
            print("  ::warning::日次メッセージ: daily_messages の読み取りに失敗 (%s, attempt %d)" % (type(e).__name__, attempt))
        if attempt < 3:
            time.sleep(10)
    return None, None


def check_daily_message(issues):
    """問題があれば Issue (+メール) を出し、解消していれば Issue を close する。配信できなかった件数を返す。"""
    if not DAILY_MESSAGE_CHECK:
        print("日次メッセージ: この repo では検査しません (DAILY_MESSAGE_CHECK != 1)")
        return 0
    dry_run = bool(DAILY_MESSAGE_AS_OF)
    if dry_run:
        try:
            as_of = datetime.datetime.fromisoformat(DAILY_MESSAGE_AS_OF.replace("Z", "+00:00"))
        except ValueError:
            raise SystemExit("DAILY_MESSAGE_AS_OF が ISO 8601 ではありません (例 2026-12-03T00:10:00+09:00)")
        if as_of.tzinfo is None:
            raise SystemExit("DAILY_MESSAGE_AS_OF にはタイムゾーンを付けてください (例 2026-12-03T00:10:00+09:00)")
    else:
        as_of = now()
    now_jst = as_of.astimezone(JST)
    oldest = daily_slot_windows(now_jst)[0][0]
    present, read_error = fetch_daily_present(oldest, as_of.astimezone(datetime.timezone.utc))
    if present is None and read_error is None:
        print("日次メッセージ: 一過性の失敗で読み取れなかったので今回は判定しません (Issue はそのまま)")
        return 0
    if read_error is not None:
        problem, missing, present = read_error, [("?", "?")], set()
    else:
        problem, missing = judge_daily(now_jst, present)
    made = sorted(k for k in present if k[0] >= oldest)
    print("日次メッセージ: 判定時刻 %s JST・作られている枠 %s・連続して欠けた枠 %s" % (
        now_jst.strftime("%Y-%m-%d %H:%M"),
        ", ".join("%s/%s" % k for k in made) or "なし",
        ", ".join("%s/%s" % k for k in missing) or "なし"))
    if dry_run:
        print("日次メッセージ: [試験] 判定=%s (DAILY_MESSAGE_AS_OF 指定のため Issue/メールは触りません)" % (problem or "健全"))
        return 0
    if problem is not None:
        if DAILY_TITLE in issues:
            print("  既報 (open issue #%s) のため通知 skip: 日次メッセージ" % issues[DAILY_TITLE])
            return 0
        runs_url = "https://github.com/%s/%s/actions/workflows/daily-message.yml" % (OWNER, PUB_REPO)
        body = ("自動監視 (health-check) が、日次メッセージ（今日のひとこと）が作られていないことを検出しました。\n\n"
                "| 項目 | 内容 |\n|---|---|\n"
                "| 検出内容 | **%s** |\n"
                "| 判定時刻 (JST) | %s |\n"
                "| 判定の方法 | daily_messages に (日付, 枠) の行があるか（workflow の成否ではない） |\n"
                "| 生成 workflow の実行記録 | %s |\n\n"
                "### 主な原因の候補\n"
                "- `/api/cron/daily-message` が Gemini / 天気 API の失敗で 502 を返している（2026-12-02 は Gemini の 429）\n"
                "- `CRON_SECRET` の不一致（401）や Vercel 側の遮断\n"
                "- 呼び出し側（public-cron の定期実行と RPi5 の cron）がどちらも止まっている\n\n"
                "### 対応\n"
                "1. 上の実行記録で API の応答（HTTP コードと本文）を確認\n"
                "2. 原因を修正\n"
                "3. daily-message を手動 dispatch（slot=all）で再実行し、新しい回が作られることを確認\n\n"
                "※ この issue は新しい回が作られると自動 close されます。手動 close も可。") % (
                    problem, now_jst.strftime("%Y-%m-%d %H:%M"), runs_url)
        delivered = False
        issue_url = runs_url
        try:
            created_issue = gh("/repos/%s/%s/issues" % (OWNER, PRIV_REPO), APP_TOKEN, "POST", {"title": DAILY_TITLE, "body": body})
            issue_url = created_issue.get("html_url", runs_url)
            print("  issue 作成: %s" % issue_url)
            delivered = True
        except urllib.error.HTTPError as e:
            print("  ::warning::issue 作成失敗: HTTP %s %s" % (e.code, e.read()[:200]))
        except Exception as e:
            print("  ::warning::issue 作成失敗: %s" % type(e).__name__)
        if send_email("日次メッセージ: %s" % problem, issue_url):
            delivered = True
        if not delivered:
            print("  ::error::日次メッセージの異常を検出したが issue/メールどちらも配信できませんでした")
            return 1
        return 0
    if DAILY_TITLE in issues and not missing:
        num = issues[DAILY_TITLE]
        try:
            gh("/repos/%s/%s/issues/%d/comments" % (OWNER, PRIV_REPO, num), APP_TOKEN, "POST", {"body": "✅ 自動監視: 日次メッセージが再び作られていることを確認したため自動 close します。 (判定時刻 %s JST)" % now_jst.strftime("%Y-%m-%d %H:%M")})
            gh("/repos/%s/%s/issues/%d" % (OWNER, PRIV_REPO, num), APP_TOKEN, "PATCH", {"state": "closed"})
            print("  復旧検出: issue #%d を close" % num)
        except urllib.error.HTTPError as e:
            print("  ::warning::issue #%d の close 失敗: HTTP %s" % (num, e.code))
        except Exception as e:
            print("  ::warning::issue #%d の close 失敗: %s" % (num, type(e).__name__))
    return 0


def main():
    statuses = {}
    for wf in WORKFLOWS:
        run = latest_completed_run(wf)
        if run is None:
            print("%s: completed run なし" % wf)
            continue
        a = age_sec(run.get("created_at", "")) if run.get("created_at") else 1e12
        print("%s: 最新 conclusion=%s age=%.0fs url=%s" % (wf, run.get("conclusion"), a, run.get("html_url", "")))
        statuses[wf] = {"conclusion": run.get("conclusion"), "age": a, "created": run.get("created_at", ""), "url": run.get("html_url", ""), "id": run.get("id")}
    if FORCE_TEST:
        print("HEALTHCHECK_FORCE_TEST=1: 合成異常 (失敗+liveness) を注入してアラート経路を検証")
        statuses["__selftest_fail__"] = {"conclusion": "failure", "age": 0.0, "created": now().strftime("%Y-%m-%dT%H:%M:%SZ"), "url": "https://github.com/%s/%s/actions" % (OWNER, PUB_REPO)}
        statuses["__selftest_liveness__"] = {"conclusion": "success", "age": 999999.0, "created": now().strftime("%Y-%m-%dT%H:%M:%SZ"), "url": "https://github.com/%s/%s/actions" % (OWNER, PUB_REPO)}
        LIVENESS["__selftest_liveness__"] = 10800
    issues = open_monitor_issues()
    undelivered = 0
    for wf, st in statuses.items():
        title = title_for(wf)
        problem = detect_problem(wf, st)
        if problem is not None:
            if st.get("id") and infra_outage(st):
                print("  ::warning::%s: GitHub 側の Actions 障害と判断し通知を抑制しました (conclusion=%s)。障害が明けても継続していれば次回の毎時チェックで通知します。" % (wf, st["conclusion"]))
                continue
            if title in issues:
                print("  既報 (open issue #%s) のため通知 skip: %s" % (issues[title], wf))
                continue
            body = ("自動監視 (health-check) が member パイプラインの異常を検出しました。\n\n"
                    "| 項目 | 内容 |\n|---|---|\n"
                    "| ワークフロー | `%s` (リポ `%s`) |\n"
                    "| 検出内容 | **%s** |\n"
                    "| 直近 conclusion | %s |\n"
                    "| 直近実行時刻 (UTC) | %s |\n"
                    "| 実行ログ | %s |\n\n"
                    "### 主な原因の候補\n"
                    "- GitHub App `%s` の権限不足 (Pull requests / Issues / Contents の write)\n"
                    "- Supabase service_role key / secret の drift\n"
                    "- public-cron の secret 不一致 / cron schedule の自動停止\n\n"
                    "### 対応\n"
                    "1. 上記ログで失敗ステップを特定\n"
                    "2. 原因を修正\n"
                    "3. 当該ワークフローを手動 dispatch で再実行し success を確認\n\n"
                    "※ この issue は問題が解消すると自動 close されます。手動 close も可。") % (wf, PUB_REPO, problem, st["conclusion"], st["created"], st["url"], APP_NAME)
            delivered = False
            issue_url = st["url"]
            try:
                created_issue = gh("/repos/%s/%s/issues" % (OWNER, PRIV_REPO), APP_TOKEN, "POST", {"title": title, "body": body})
                issue_url = created_issue.get("html_url", st["url"])
                print("  issue 作成: %s" % issue_url)
                delivered = True
            except urllib.error.HTTPError as e:
                print("  ::warning::issue 作成失敗: HTTP %s %s" % (e.code, e.read()[:200]))
            if send_email("%s: %s" % (wf, problem), issue_url):
                delivered = True
            if not delivered:
                undelivered = undelivered + 1
                print("  ::error::%s の異常を検出したが issue/メールどちらも配信できませんでした" % wf)
        else:
            if title in issues:
                num = issues[title]
                try:
                    gh("/repos/%s/%s/issues/%d/comments" % (OWNER, PRIV_REPO, num), APP_TOKEN, "POST", {"body": "✅ 自動監視: `%s` の問題が解消したことを確認したため自動 close します。 (%s)" % (wf, st["url"])})
                    gh("/repos/%s/%s/issues/%d" % (OWNER, PRIV_REPO, num), APP_TOKEN, "PATCH", {"state": "closed"})
                    print("  復旧検出: issue #%d を close" % num)
                except urllib.error.HTTPError as e:
                    print("  ::warning::issue #%d の close 失敗: HTTP %s" % (num, e.code))
    undelivered = undelivered + check_daily_message(issues)
    if undelivered > 0:
        raise SystemExit("alert 配信に失敗した異常が %d 件あります" % undelivered)
    print("✅ パイプライン監視ステップ完了")


if __name__ == "__main__":
    main()
