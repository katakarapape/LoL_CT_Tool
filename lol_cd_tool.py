"""LoL 敵スキルCD一覧ツール

ピック画面では LoL クライアントの LCU API、試合中は Riot 公式の Live Client Data API から
敵チームのチャンピオンを取得し、Data Dragon のデータを元に Q/W/E/R の基本クールダウンを一覧表示する。

使い方:
    python lol_cd_tool.py                      # 普通に起動
    pythonw lol_cd_tool.py --resident          # 常駐（ピック画面で自動表示）
    python lol_cd_tool.py --install-startup    # Windows ログイン時に常駐起動するよう登録
                                               # （ウィンドウのチェックボックスからも可）
    python lol_cd_tool.py --uninstall-startup  # 登録解除
    python lol_cd_tool.py --mock sample_allgamedata.json   # 試合外での表示確認
"""

import argparse
import base64
import html
import json
import os
import queue
import socket
import ssl
import subprocess
import sys
import threading
import re
import time
import tkinter as tk
import tkinter.font as tkfont
import tkinter.ttk as ttk
import urllib.parse
import urllib.request
from pathlib import Path

VERSION = "dev"  # リリース時に GitHub Actions がタグ名（v1.2.3 → 1.2.3）で書き換える
GITHUB_REPO = "katakarapape/LoL_CT_Tool"
EXE_ASSET = "LoL_CT_Tool.exe"
# 更新確認の間隔（日）。設定 update_days で変更でき、0 なら確認しない
UPDATE_DAY_CHOICES = [(1, "毎日"), (3, "3日ごと"), (7, "1週間ごと"), (14, "2週間ごと"),
                      (30, "30日ごと"), (0, "確認しない")]
LIVE_URL = "https://127.0.0.1:2999/liveclientdata/allgamedata"
DDRAGON = "https://ddragon.leagueoflegends.com"
LOCALE = "ja_JP"
FROZEN = getattr(sys, "frozen", False)  # PyInstaller で exe 化されているか
APP_DIR = Path(sys.executable if FROZEN else __file__).resolve().parent
CACHE_DIR = Path(os.environ.get("LOCALAPPDATA", APP_DIR)) / "LoL_CT_Tool" / "cache"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def dev_version_label():
    """リリース版でなければ git のタグから『1.0.23（開発版）』のような表示を作る。
    タグより後のコミットがあれば『1.0.23+2』、未コミットの変更があれば『・変更あり』を付ける。
    git が使えなければ 'dev'。更新確認などの判定には VERSION（'dev'）のほうを使う。"""
    if VERSION != "dev":
        return VERSION
    if FROZEN:
        return "dev"
    try:
        out = subprocess.run(["git", "describe", "--tags", "--dirty", "--match", "v*"],
                             cwd=Path(__file__).resolve().parent, capture_output=True, text=True,
                             timeout=5, creationflags=NO_WINDOW).stdout.strip()
    except Exception:
        return "dev"
    m = re.fullmatch(r"v([\d.]+)(?:-(\d+)-g[0-9a-f]+)?(-dirty)?", out)
    if not m:
        return "dev"
    label = m.group(1) + (f"+{m.group(2)}" if m.group(2) else "")
    return label + ("（開発版・変更あり）" if m.group(3) else "（開発版）")


VERSION_LABEL = dev_version_label()  # ウィンドウのタイトルなどに出す版
SETTINGS_PATH = CACHE_DIR.parent / "settings.json"
LAST_UPDATE_CHECK_PATH = CACHE_DIR.parent / "last_update_check"  # 最後に更新を確認した UNIX 時刻
# show_on: 常駐時に表示するタイミング "champselect"=ピック画面から / "client"=クライアント起動時から
# update_days: 何日ごとに GitHub の新バージョンを確認するか（0=確認しない）
# spell_layout: スキルCDの並び "grid"=Q W / E R の2×2 / "row"=横4列 / "column"=縦4行
# timer_voice: 試合時間の節目（VOICE_TIMES）を音声で知らせるか
# voice_advance: タイマー音声を節目より何秒早く読み上げるか（0.0〜VOICE_ADVANCE_MAX）
# summoner_minsec: サモナースペルのCDを '300' ではなく '5:00'（分:秒）で表示するか
# timer_minsec: タイマー欄の秒で書いた時間（バフ・アイテム）を '180' ではなく '3:00' で表示するか
# compare: 試合外の見比べ欄で選んだチャンピオンID（未選択は ""。10体表示のときは10枠まで使う）
# two_columns: チャンピオンのカードを2列に並べる
# ten_mode: 10体表示。試合中・ピック画面は味方も表示し、試合外の見比べ欄を10枠にする
DEFAULT_SETTINGS = {"show_on": "champselect", "update_days": 7, "spell_layout": "grid",
                    "timer_voice": False, "voice_advance": 0.0, "summoner_minsec": False,
                    "timer_minsec": False, "compare": ["", ""], "ten_mode": False,
                    "two_columns": False}
TWO_COLUMN_WIDTH = 1180  # 2列表示にしたとき、ウィンドウがこれより狭ければこの幅まで広げる
COMPARE_SLOTS_TEN = 10  # 10体表示のときの見比べ欄の数（通常は2）
DEFAULT_LOL_DIR = Path(r"C:\Riot Games\League of Legends")
STARTUP_LINK = (Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs/Startup"
                / "LoL 敵スキルCD一覧.lnk")
SINGLE_INSTANCE_PORT = 47555
POLL_MS = 2000

# ピック画面以降、ウィンドウを表示しておくクライアントのフェーズ
SHOW_PHASES = {"ChampSelect", "GameStart", "InProgress", "Reconnect"}

POSITION_ORDER = ["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"]
POSITION_LABEL = {
    "TOP": "TOP", "JUNGLE": "JG", "MIDDLE": "MID", "BOTTOM": "ADC", "UTILITY": "SUP",
}
# LCU の assignedPosition は小文字・呼び名が異なる
LCU_POSITION = {"top": "TOP", "jungle": "JUNGLE", "middle": "MIDDLE", "bottom": "BOTTOM",
                "utility": "UTILITY"}
SPELL_KEYS = ["Q", "W", "E", "R"]
# スキルCDの並び: (設定値, ツールチップ, アイコンのマス (列, 行) の一覧)
SPELL_LAYOUTS = [("grid", "2×2（Q W / E R）", [(0, 0), (1, 0), (0, 1), (1, 1)]),
                 ("row", "横4列（Q W E R）", [(0, 0), (1, 0), (2, 0), (3, 0)]),
                 ("column", "縦4行（Q / W / E / R）", [(0, 0), (0, 1), (0, 2), (0, 3)])]

BG = "#10141c"
CARD_BG = "#1a2130"
CARD_HL = "#2a2a12"
CARD_ME = "#14283a"  # 自分のカード
ME_FG = "#7fd0ff"
FG = "#e6e6e6"
SUB = "#8a93a6"
GOLD = "#f0c040"
KEY_FG = "#6fb6ff"
PASSIVE_FG = "#c8cdd8"

# Live Client / LCU API は自己署名証明書なので検証を無効にする（localhost 専用）
_LOCAL_SSL = ssl.create_default_context()
_LOCAL_SSL.check_hostname = False
_LOCAL_SSL.verify_mode = ssl.CERT_NONE


def http_json(url, timeout=5, context=None, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout, context=context) as r:
        return json.loads(r.read().decode("utf-8"))


def _version_tuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


_UPDATE_LOCK = threading.Lock()  # 自動確認と「今すぐ確認」が同時に差し替えないように
_updated_to = None  # この起動中に差し替え済みのバージョン


def apply_update():
    """GitHub の最新リリースが今の exe より新しければダウンロードして差し替える。

    実行中の exe は上書きできないが名前変更はできるので、今の exe を .old に退避して
    新しい exe を同じ名前で置く（次回起動から新版。.old は次回起動時に削除）。
    """
    global _updated_to
    if not FROZEN or VERSION == "dev":
        return None
    with _UPDATE_LOCK:
        if _updated_to is None:
            _updated_to = _download_update()
        return _updated_to


def _download_update():
    headers = {"User-Agent": f"LoL_CT_Tool/{VERSION}", "Accept": "application/vnd.github+json"}
    rel = http_json(f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
                    timeout=10, headers=headers)
    latest = rel.get("tag_name", "")
    if _version_tuple(latest) <= _version_tuple(VERSION):
        return None
    asset = next((a for a in rel.get("assets", []) if a["name"] == EXE_ASSET), None)
    if asset is None:
        return None
    exe = Path(sys.executable)
    tmp = exe.with_name(exe.name + ".download")
    req = urllib.request.Request(asset["browser_download_url"], headers={"User-Agent": headers["User-Agent"]})
    with urllib.request.urlopen(req, timeout=60) as r:
        tmp.write_bytes(r.read())
    if tmp.stat().st_size != asset["size"]:
        tmp.unlink()
        raise OSError("ダウンロードしたファイルのサイズが一致しません")
    old = exe.with_name(exe.name + ".old")
    old.unlink(missing_ok=True)
    exe.rename(old)
    try:
        tmp.rename(exe)
    except OSError:
        old.rename(exe)  # 失敗したら元に戻す
        raise
    return latest


def update_worker(on_updated):
    """前回の確認から設定日数（update_days）が経っていれば更新を確認する（バックグラウンド）。

    起動時と、常駐中は1時間ごとに「確認する時期か」を見る。設定は毎回読み直すので、
    ウィンドウで間隔を変えると常駐側にも反映される。
    """
    if not FROZEN:
        return
    exe = Path(sys.executable)
    try:
        exe.with_name(exe.name + ".old").unlink(missing_ok=True)  # 前回更新の残骸
    except OSError:
        pass
    while True:
        days = load_settings()["update_days"]
        try:
            last = float(LAST_UPDATE_CHECK_PATH.read_text())
        except (OSError, ValueError):
            last = 0
        if days > 0 and time.time() - last >= days * 86400:
            try:
                latest = apply_update()
                LAST_UPDATE_CHECK_PATH.parent.mkdir(parents=True, exist_ok=True)
                LAST_UPDATE_CHECK_PATH.write_text(str(time.time()))
                if latest:
                    on_updated(latest)
                    return  # 差し替え済み。以降は次回起動の新版に任せる
            except Exception:
                pass  # オフライン等は1時間後に再試行
        time.sleep(3600)


def load_champion_data():
    """最新パッチの championFull.json を取得（cache/ に保存し同パッチなら再利用）。"""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        version = http_json(f"{DDRAGON}/api/versions.json")[0]
    except Exception:
        cached = sorted(CACHE_DIR.glob(f"championFull_*_{LOCALE}.json"))
        if not cached:
            raise
        path = cached[-1]
        version = path.stem.split("_")[1]
        return version, json.loads(path.read_text(encoding="utf-8"))["data"]

    path = CACHE_DIR / f"championFull_{version}_{LOCALE}.json"
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
    else:
        data = http_json(f"{DDRAGON}/cdn/{version}/data/{LOCALE}/championFull.json", timeout=30)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        for old in CACHE_DIR.glob(f"championFull_*_{LOCALE}.json"):
            if old != path:
                old.unlink()
    return version, data["data"]


# --- サモナースペル -----------------------------------------------------------
# 表示順（Data Dragon のID）。真TP・クエストTPは Data Dragon に無いので下で別途定義
SUMMONER_ORDER = ["SummonerFlash", "SummonerDot", "SummonerTeleport", "UnleashedTeleport",
                  "QuestTeleport", "SummonerHaste", "SummonerHeal", "SummonerBarrier",
                  "SummonerExhaust", "SummonerBoost", "SummonerSmite"]
UNLEASHED_TP_ICON = ("https://raw.communitydragon.org/latest/game/data/spells/icons2d/"
                     "unleashed_teleport_new.png")
# LoL Wiki の Teleport 記事より（2026-10 / パッチ 16.20 時点）。変わったらここを書き換える
EXTRA_SUMMONERS = {
    "UnleashedTeleport": {"name": "真TP", "cd": "330→240", "sub": "10分〜\nLv1→10"},
    "QuestTeleport": {"name": "クエストTP", "cd": "390", "sub": "TP持ちは\n300→210"},
}
SUMMONER_SUB = {"SummonerTeleport": "10分で\n真TPに", "SummonerSmite": "チャージ式\n最大2\n間隔15"}
# Data Dragon の cooldownBurn がチャージ時間でないスペルの上書き（スマイトの 15 は連続使用の間隔）。
# LoL Wiki の Smite 記事より（2026-10 / パッチ 16.20 時点）。変わったらここを書き換える
SUMMONER_CD_OVERRIDE = {"SummonerSmite": "90"}


def load_summoners(version):
    """[(id, 名前, CD表示, 補足, アイコンのローカルパス)] を表示順で返す。"""
    icon_dir = CACHE_DIR / "icons" / version
    icon_dir.mkdir(parents=True, exist_ok=True)
    for old in (CACHE_DIR / "icons").iterdir():
        if old.is_dir() and old != icon_dir:
            for f in old.iterdir():
                f.unlink()
            old.rmdir()

    def icon(name, url):
        path = icon_dir / name
        if not path.exists():
            req = urllib.request.Request(url, headers={"User-Agent": "LoL_CT_Tool/1.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                path.write_bytes(r.read())
        return path

    data = http_json(f"{DDRAGON}/cdn/{version}/data/{LOCALE}/summoner.json")["data"]
    result = []
    for sid in SUMMONER_ORDER:
        try:
            if sid in EXTRA_SUMMONERS:
                e = EXTRA_SUMMONERS[sid]
                path = icon("UnleashedTeleport.png", UNLEASHED_TP_ICON)
                result.append((sid, e["name"], e["cd"], e["sub"], path))
            elif sid in data:
                s = data[sid]
                path = icon(s["image"]["full"],
                            f"{DDRAGON}/cdn/{version}/img/spell/{s['image']['full']}")
                cd = SUMMONER_CD_OVERRIDE.get(sid) or cd_range(s["cooldownBurn"])
                result.append((sid, s["name"], cd,
                               SUMMONER_SUB.get(sid, ""), path))
        except Exception:
            continue  # アイコン取得に失敗したスペルだけ飛ばす
    return result


def minsec_text(cd):
    """'300' → '5:00'、'330→240' → '5:30→4:00'。数値でない部分（'—' など）はそのまま。"""
    def one(v):
        try:
            m, s = divmod(round(float(v)), 60)
        except ValueError:
            return v
        return f"{m}:{s:02d}"
    return "→".join(one(v) for v in cd.split("→"))


# --- オブジェクト・アイテムのタイマー -------------------------------------------
# (名前, 時間, 補足)。Data Dragon に無いので固定値。時間は試合時刻なら '分:秒'、長さなら秒で書く
# （秒のものは設定 timer_minsec で分:秒表示に切り替わる）。
# LoL Wiki の各記事より（2026-10 / パッチ 16.20 時点）。変わったらここを書き換える
TIMERS = [
    ("カニ", "2:55", "川の両側\n再出現 2:30"),
    ("ドラゴン", "5:00", "再出現 5:00"),
    ("エルダー", "6:00", "ソウル後\n再出現 6:00"),
    ("ヴォイドクラブ", "8:00", "14:45 消滅\n再出現なし"),
    ("ヘラルド", "15:00", "19:45 消滅"),
    ("バロン", "20:00", "再出現 6:00"),
    ("バロンバフ", "180", "効果時間(秒)"),
    ("エルダーバフ", "150", "効果時間(秒)"),
    ("ゾーニャ", "120", "アクティブCD"),
    ("GA", "300", "復活CD"),
]

# 試合時間の音声案内の節目（試合開始からの秒数）。
# 主なオブジェクトの初出現（カニ・ドラゴン・ヴォイドクラブ・ヘラルド・バロン）と25/30分
VOICE_MARKS = [175, 300, 480, 900, 1200, 1500, 1800]
VOICE_LEAD_SEC = 90  # 各節目のこの秒数前（1分半前）にも、その時点の経過時間を読み上げる


def elapsed_text(sec):
    """175 → '2分55秒経過'、300 → '5分経過'。"""
    m, s = divmod(sec, 60)
    return f"{m}分{s}秒経過" if s else f"{m}分経過"


# (試合開始からの秒数, 読み上げる文) を時刻順に
VOICE_TIMES = sorted((t, elapsed_text(t)) for t in
                     {*VOICE_MARKS, *(m - VOICE_LEAD_SEC for m in VOICE_MARKS)})
# 途中参加・再接続（前回の試合時間が無い）とき、節目からこれ以上過ぎていたら読まない（一斉に読まない）
VOICE_LATE_SEC = 10
VOICE_ADVANCE_MAX = 60.0


def speak(text):
    """Windows 標準の音声合成（System.Speech）で読み上げる。終わるまで戻らないので別スレッドで呼ぶ。"""
    ps = ("Add-Type -AssemblyName System.Speech;"
          "(New-Object System.Speech.Synthesis.SpeechSynthesizer).Speak($env:SPEAK_TEXT)")
    subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                   env=dict(os.environ, SPEAK_TEXT=text), creationflags=NO_WINDOW)


def due_voice_lines(prev_time, now, announced):
    """前回の試合時間 prev_time から now までに来た節目のうち、まだ読んでいないもの。

    試合を追えている間は、練習ツールの早送りで飛び越えた節目も読む（一度に複数越えたら最後の1つだけ）。
    途中参加・再接続（prev_time < 0）では遅すぎる節目は読まない。
    """
    due = [(sec, text) for sec, text in VOICE_TIMES
           if sec not in announced and prev_time < sec <= now
           and (prev_time >= 0 or now - sec < VOICE_LATE_SEC)]
    return due[-1:]


# --- 通常攻撃の射程 -------------------------------------------------------------
# Data Dragon の attackrange は Lv1 の値のみ。レベルで射程が伸びるチャンピオンは最大値を固定で持つ。
# LoL Wiki の各記事より（2026-10 / パッチ 16.20 時点）。変わったらここを書き換える
# チャンピオンID → (Lv1の射程, 最大射程, 最大になるLv)
RANGE_SCALING = {
    "Tristana": (550, 718, 18),  # パッシブ: 0〜167.65（レベル比例）
    "Kayle": (175, 625, 16),     # Lv6 で 525、Lv16 で 625
    "Gnar": (400, 500, 18),      # ミニナー: 175 + 225〜325（レベル比例）。メガナーは 175
}


# 形態が変わるチャンピオン。Data Dragon のスキル名は「A/B」と両形態を併記しているが、
# 射程は片方（A）の形態の値しか無いので、もう一方（B）の形態の射程を固定で持つ。
# LoL Wiki の各記事より（2026-10 時点）。'' は射程なし（自身対象など）
# チャンピオンID → (もう一方の形態名, その形態の通常攻撃射程, {スキルキー: 射程})
ALT_FORMS = {
    # ジェイス・エリス・ニダリーのスキルは SPLIT_FORMS で形態ごとに2行で出す（ここは通常攻撃の射程だけ）
    "Jayce": ("キャノン", 500, {}),
    "Elise": ("蜘蛛", 125, {}),
    "Nidalee": ("クーガー", 125, {}),
    "Gnar": ("メガ", 175, {"Q": "1150", "W": "550", "E": "675"}),
}


def attack_range_text(champ):
    """'射程 550' / レベルで伸びる場合は '射程 550→718 (Lv18)'。
    形態が変わる場合はもう一方の形態の射程を ' / 蜘蛛 125' のように添える。"""
    scaling = RANGE_SCALING.get(champ["id"])
    if scaling:
        lv1, top, lv = scaling
        text = f"射程 {lv1}→{top} (Lv{lv})"
    else:
        text = f"射程 {round(champ['stats']['attackrange'])}"
    alt = ALT_FORMS.get(champ["id"])
    if alt:
        text += f" / {alt[0]} {alt[1]}"
    return text


# 通常攻撃を強化する・射程を伸ばすスキル。Data Dragon の rangeBurn は実際の通常攻撃の射程と
# 合わない（レネクトンW=300、ナサスQ=255 など）ので、強化中の通常攻撃の射程（合計値）を固定で持ち
# 'AA175' のように表示する。LoL Wiki の各記事より（2026-11 / V26.22 時点）
# チャンピオンID → {スキルキー: (強化中のAA射程, Data Dragon の射程も残すか)}
#   残す: スキル自体に意味のある射程があるもの（ニーラQの斬撃、エコーEのダッシュなど）
AA_EMPOWER = {
    "Renekton": {"W": ("175", False), "R": ("150", False)},
    "Jax": {"W": ("175", False)},
    "Nasus": {"Q": ("175", False), "R": ("175", True)},
    "Kassadin": {"W": ("200", False)},
    "MonkeyKing": {"Q": ("310→350", False)},
    "KogMaw": {"W": ("630→710", False)},
    "Twitch": {"R": ("850", False)},
    "Jinx": {"Q": ("625→725", False)},
    "Nilah": {"Q": ("350", True)},
    "Yorick": {"Q": ("225", False)},
    "Illaoi": {"W": ("350", False)},
    "Ekko": {"E": ("425", True)},
    "Darius": {"W": ("200", False)},
    "Trundle": {"Q": ("200", False)},
    "Leona": {"Q": ("175", False)},
    "Rengar": {"Q": ("150", False)},
    "Volibear": {"Q": ("175", False)},
    "Shyvana": {"Q": ("200", False)},
    "Sett": {"Q": ("175", False)},
    "Camille": {"Q": ("175", False)},
    "Vi": {"E": ("175", False)},
    "Udyr": {"Q": ("175", False)},
    "Hecarim": {"E": ("225〜425", False)},  # 移動距離に応じて伸びる
    "Zaahen": {"Q": ("200", False)},  # 初回・再発動とも次のAAが +25（V26.22 時点）
    "Malphite": {"W": ("175", False)},  # 次のAAが +50（基本 125。V26.09 時点）
}


# 同じスキルで射程が変わるもの。Data Dragon の rangeBurn は1つの値しか持たないので固定で持つ。
# LoL Wiki の各記事より（2026-11 / V26.23 時点。Wiki に数値が無いものは CommunityDragon のゲームデータ）
#   長押しチャージ: '575〜1200'（最短〜最長）
#   段階・対象で変わる: '450 Q3 1050'（通常 → 3段目）、'250 味方700' など
# チャンピオンID → {スキルキー: 表示文字列}
SPECIAL_RANGE = {
    "Pantheon": {"Q": "575〜1200"},
    "Varus": {"Q": "895〜1595"},
    "Xerath": {"Q": "700〜1450"},
    "Vi": {"Q": "250〜725"},
    "Poppy": {"R": "500〜1200"},
    "Pyke": {"Q": "400〜1100"},
    "Sion": {"Q": "500〜850"},
    "Zac": {"E": "最大1200→1800"},  # 最短は Wiki に記載なし。最長がランクで伸びる（DDragon は 300）
    # W は表示範囲が 250→600 に伸びる（CommunityDragon の castRange / mCastRangeGrowthMax）
    # Q はチャージではないが、3段目の衝撃波だけ射程が違う（RectangleLength 465 / Q3Missile 表示 800）
    # E は場所指定のダッシュ 250、味方を指定すると 700（KSanteEAllyDash の DashRange）
    "KSante": {"Q": "465 Q3 800", "W": "250〜600", "E": "250 味方700"},
    "Darius": {"Q": "内240 外460"},  # 内側 240 は柄（ダメージ減）、刃は 240〜460（V26.21 時点）
    "Yone": {"Q": "450 Q3 1050"},
    "Yasuo": {"Q": "450 Q3 1150"},
    "Riven": {"R": "R2 1100"},  # 再発動の Wind Slash。Q の3段目は範囲が広がるが数値の記載なし
    # Q1 は 625 の長方形、Q2 は 475、Q3 は 200 先を中心にした半径 300 の円（先端まで 500）
    "Aatrox": {"Q": "Q1 625 Q2 475 Q3 500"},
    # E の再発動はマークした敵へ距離無制限でダッシュ。Q は扇形で TARGET RANGE 500（DDragon は 550）。
    # R はゲーム内の照準表示の射程（CommunityDragon の castRangeDisplayOverride）: R1 675、R2 575。
    # 実際のダッシュは R1 750（敵に当たると最大 900）、R2 800 だが、表示が紛らわしいので出さない（2026-12 時点）
    "Akali": {"Q": "500", "E": "825 E2 全域", "R": "R1 675 R2 575"},
    "LeeSin": {"Q": "1200 Q2 1250", "E": "450 E2 550"},
    # Q1 は半径 400 の扇（180°）、Q2 は長さ 650 の直線（DDragon の 650 は Q2 の値）。V26.20 時点
    "Ambessa": {"Q": "Q1 400 Q2 650"},
    # E は 350 ダッシュしてから半径 375 の円で斬る（外縁 200〜375 は追加DM）。V26.22 時点
    "Zaahen": {"E": "ダッシュ350 円375"},
}

# パッシブの射程・ダッシュ距離。Data Dragon にパッシブの射程は無いので固定で持つ。
# LoL Wiki の各記事より（2026-11 / V26.20 時点）
PASSIVE_RANGE = {
    "Ambessa": "ダッシュ175〜350",  # スキル後の移動・攻撃で短くダッシュ（Target Range 175-350）
    # リング（半径500）から出ると 4 秒間、次の AA の射程が2倍（基本 125 → 250）。V26.24 時点
    "Akali": "AA250 4秒",
}


# 1つのスキル枠に2つの形態のスキルがあり、CD・射程が別のもの。Q1/Q2 のように2行で表示する。
# Data Dragon は1つ目の形態の値しか持たないので固定で持つ。LoL Wiki の各記事より
# （レク＝サイ: 2026-12 / V26.13 時点。潜伏Qは JP Wiki が 1650、英語版が 1500 で英語版を採用）
# チャンピオンID → ((1行目の形態名, 2行目の形態名), {スキルキー: ((名前, CD, 射程), (名前, CD, 射程))})
#   JP Wiki の説明文は 2行目のスキル名で始まる行から後ろを2行目の説明として分ける
SPLIT_FORMS = {
    "RekSai": (("非潜伏", "潜伏"), {
        "Q": (("女王の怒り", "4/3.5/3/2.5/2", "325"), ("獲物定め", "10", "1500")),
        "W": (("潜伏", "4", "ソナー1500"), ("襲撃", "1", "円250")),  # 同じ敵への打ち上げは 10→6 秒に1回
        "E": (("激情の牙", "6", "250"), ("掘削", "18/17/16/15/14", "850")),
    }),
    # 以下は JP Wiki の各ページより（2026-12 時点）。1行目は Data Dragon と同じ形態
    # エリスの蜘蛛E は JP Wiki が 750、英語版 LoL Wiki が 825 で、以前から表示していた英語版を採用
    "Elise": (("ヒト", "蜘蛛"), {
        "Q": (("神経毒", "6", "615"), ("毒牙", "6", "475")),
        "W": (("子蜘蛛爆弾", "12", "950"), ("猛食", "6", "")),
        "E": (("繭化", "12/11.5/11/10.5/10", "1075"), ("蜘蛛の糸", "22/21/20/19/18", "825")),
    }),
    "Jayce": (("ハンマー", "キャノン"), {
        "Q": (("スカイバスター", "16/14/12/10/8/6", "600"), ("ショックブラスト", "8", "1050 E1600")),
        "W": (("ライトニング", "10", "285"), ("ハイパーチャージ", "13/11.4/9.8/8.2/6.6/5", "")),
        "E": (("サンダーブロー", "20/18/16/14/12/10", "240"), ("アクセルゲート", "16", "650")),
    }),
    "Nidalee": (("ヒト", "クーガー"), {
        "Q": (("槍投げ", "6", "1500"), ("テイクダウン", "6", "AA200")),
        "W": (("虎挟み", "13/12/11/10/9", "900"), ("ジャンプ", "6", "375 印750")),  # 印=マーキング中の敵へ
        "E": (("高揚", "12", "900"), ("クロウ", "6", "300")),
    }),
}


def split_wiki_text(text, second_name):
    """JP Wiki の説明文を2つの形態に分ける。分けられなければ (text, text)。"""
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if i and line.startswith(second_name):
            return "\n".join(lines[:i]), "\n".join(lines[i:])
    return text, text


# 時間経過でチャージ（スタック）が溜まるスキル。Data Dragon の CD は連続で使うときの CD（固定CD）
# なので、CD 欄にはチャージ1つが溜まる時間を出し、その後ろに「連0.5」のように連続使用の CD を添える。
# CommunityDragon のゲームデータ（mAmmoRechargeTime / mMaxAmmo / cooldownTime）で全チャンピオンを
# 洗い出し、LoL Wiki で確認（2026-12 / V26.23 時点）。
#   除外: ルブランR・ワーウィックW・カーサスQ（内部でチャージを使うだけで、溜まる時間 < CD）、
#         ケイルドの降馬Q（Data Dragon に無い形態）、シンドラQ（欠片40個で2チャージになる条件付き）
# チャンピオンID → {スキルキー: (チャージが溜まる時間, 連続で使うときの CD, 最大チャージ数)}
AMMO_SKILLS = {
    "Amumu": {"Q": ("16/15/14/13/12", "3", "2")},
    "Ashe": {"E": ("90/80/70/60/50", "5", "2")},
    "Azir": {"W": ("12/10.5/9/7.5/6", "1.5", "2")},
    "Bard": {"W": ("18", "0", "2")},
    "Caitlyn": {"W": ("26/22/18/14/10", "0.5", "3/3/4/4/5")},
    "Corki": {"R": ("20", "2", "4")},
    "Gangplank": {"E": ("17/16/15/14/13", "0.5", "3/3/4/4/5")},  # 連続 CD は Wiki の固定CD
    "Heimerdinger": {"Q": ("20", "1", "3")},
    "Ivern": {"W": ("20", "0.5", "3")},
    "Jhin": {"E": ("24/21.5/19/16.5/14", "2", "2")},
    "Kalista": {"W": ("90/80/70/60/50", "30", "2")},
    "Milio": {"E": ("17/16/15/14/13", "0.5", "2")},
    "Nilah": {"E": ("26/22.5/19/15.5/12", "0.5", "2")},
    "Rumble": {"E": ("6", "0.5", "2")},
    "Teemo": {"R": ("35/30/25", "0.25", "3/4/5")},
    "Velkoz": {"W": ("18/17/16/15/14", "1.5", "2")},
    "Vi": {"E": ("12/11/10/9/8", "1", "2")},
    "Zyra": {"W": ("16/14.5/13/11.5/10", "0", "2")},
}


def ammo_repeat(champ_id, skey):
    """チャージ系スキルなら連続で使うときの CD（'0.5' など）、それ以外は None。"""
    ammo = AMMO_SKILLS.get(champ_id, {}).get(skey)
    return ammo[1] if ammo else None


def spell_entries(champ):
    """カードに並べるスキルの行: [(表示キー, 開閉キー, 名前, CD, 射程, 説明の取り出し方)]。
    説明の取り出し方は (スキルキー, 何番目の形態か or None)。
    チャージ系スキルの CD はチャージが溜まる時間（連続使用の CD は ammo_repeat で取る）。"""
    split = SPLIT_FORMS.get(champ["id"])
    entries = []
    for skey, spell in zip(SPELL_KEYS, champ["spells"]):
        forms = split[1].get(skey) if split else None
        if not forms:
            ammo = AMMO_SKILLS.get(champ["id"], {}).get(skey)
            entries.append((skey, skey, spell["name"],
                            ammo[0] if ammo else spell.get("cooldownBurn", ""),
                            champ_spell_range_text(champ, skey, spell), (skey, None)))
            continue
        for n, (name, cd, rng) in enumerate(forms):
            entries.append((f"{skey}{n + 1}", f"{skey}{n + 1}", name, cd, rng, (skey, n)))
    return entries


def champ_spell_range_text(champ, key, spell):
    """スキルの射程。形態が変わる場合はスキル名の『A/B』に合わせて '600/1050' と並べる（無い側は '—'）。
    通常攻撃を強化するスキルは強化中のAA射程を 'AA175' / '600 AA350' のように示す。
    長押しで射程が伸びる・段階で射程が変わるスキルは SPECIAL_RANGE の表示文字列。"""
    special = SPECIAL_RANGE.get(champ["id"], {}).get(key)
    if special:
        return special
    own = spell_range_text(spell.get("rangeBurn", ""))
    aa = AA_EMPOWER.get(champ["id"], {}).get(key)
    if aa:
        aa_text, keep_own = aa
        return f"{own} AA{aa_text}" if keep_own and own else f"AA{aa_text}"
    alt = ALT_FORMS.get(champ["id"])
    if not alt or key not in alt[2]:
        return own
    other = spell_range_text(alt[2][key])
    return f"{own or '—'}/{other or '—'}" if own or other else ""


# --- パッシブ説明 (LoL JP Wiki) ------------------------------------------------
# パッシブだけは LoL 日本語 Wiki のチャンピオンページから説明文をそのまま表示する。
# 敵として出てきたチャンピオンのページだけを取りに行き、パッチごとにキャッシュする。
JPWIKI = "https://www.loljp-wiki.jp/wiki/"
JPWIKI_UA = {"User-Agent": "LoL_CT_Tool/1.0 (personal cooldown viewer)"}
# スキル説明の <dl>。ページ内の並びは passive → Q/W/E（class 無し）→ ult(R)。
# ウディアは ult が無く4つ並び、アフェリオスは武器ごとの説明が間に入るので、名前で対応付ける
_SKILL_DL_RE = re.compile(
    r'<dl class="([^"]*)"[^>]*>\s*<dt>(.*?)</dt>\s*<dd>(.*?)</dd>\s*</dl>', re.S)


def _skill_name_key(name):
    """Wiki の『幻惑のオーブ (Orb of Deception)』と Data Dragon の『幻惑のオーブ』を突き合わせる形にする。"""
    return re.sub(r"[\s・/／!！]", "", name.split("(")[0])


def parse_wiki_skills(page, spell_names):
    """JP Wiki のチャンピオンページから {"name", "text", "spells": {"Q": {"name", "text"}, …}} を返す。
    spell_names は Data Dragon の Q/W/E/R の名前。パッシブが見つからなければ None。"""
    start = page.find('passive"')
    if start < 0:
        return None
    blocks = [(cls, html_to_text(dt).replace("\n", " "), html_to_text(dd))
              for cls, dt, dd in _SKILL_DL_RE.findall(page, page.rfind("<dl", 0, start))]
    if not blocks or "passive" not in blocks[0][0]:
        return None
    _, p_name, p_text = blocks[0]
    skills = []  # passive の後、最初の ult まで（ult が無ければ4つ）
    for cls, name, text in blocks[1:]:
        skills.append((cls, name, text))
        if "ult" in cls.split() or len(skills) >= 12:
            break
    by_name = {_skill_name_key(name): (name, text) for _, name, text in skills}
    plain = [(name, text) for cls, name, text in skills if "ult" not in cls.split()]
    ult = [(name, text) for cls, name, text in skills if "ult" in cls.split()]
    by_order = plain[:3] + (ult or plain[3:4])
    spells = {}
    for i, (key, ddragon_name) in enumerate(zip(SPELL_KEYS, spell_names)):
        hit = by_name.get(_skill_name_key(ddragon_name))
        if not hit and len(plain) <= 4 and i < len(by_order):
            hit = by_order[i]  # 名前が合わなくても並びが標準どおりなら順番で対応付ける
        if hit:
            spells[key] = {"name": hit[0], "text": hit[1]}
    return {"name": p_name, "text": p_text, "spells": spells}


def _norm(name):
    return re.sub(r"[^a-z0-9]", "", name.lower())


def html_to_text(s):
    s = re.sub(r"<br[^>]*>", "\n", s)
    s = re.sub(r"</p>\s*", "\n", s)
    s = re.sub(r"<[^>]+>", "", s)
    lines = [line.strip() for line in html.unescape(s).splitlines()]
    return "\n".join(line for line in lines if line)


def cd_range(burn):
    """'8/7.5/7/6.5/6' → '8→6'、'6' → '6'、CD無し → '—'。"""
    vals = [v for v in burn.split("/") if v]
    if not vals or vals == ["0"]:
        return "—"
    return vals[0] if len(set(vals)) == 1 else f"{vals[0]}→{vals[-1]}"


def spell_range_text(burn):
    """'1150' → '1150'、'1000/1100/1200' → '1000→1200'、5000以上 → '全域'。
    25000 は自身対象にも全域にも使われていて区別できないので、0・self と同じく '' を返す。"""
    vals = [v for v in burn.split("/") if v]
    try:
        nums = [float(v) for v in vals]
    except ValueError:
        return ""
    # 20 などのごく小さい値は変身（エリスR・ニダリーR）など自身対象のもの
    if not nums or max(nums) <= 25 or max(nums) >= 25000:
        return ""
    if min(nums) >= 5000:
        return "全域"
    return cd_range("/".join(vals))


def passive_cd_summary(text):
    """JP Wiki の説明文から最初の『CD: …』『固定CD: …』を拾って要約（無ければ ''）。"""
    m = re.search(r"^(?:固定)?CD\s*[:：]\s*([\d./]+)", text, re.M)
    return cd_range(m.group(1).strip("/")) + "s" if m else ""


def _http_text(url, timeout=20, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


class JpWikiPassives:
    """チャンピオンID → {"name", "text", "url"} を JP Wiki から取得（失敗時は None）。"""

    def __init__(self, version):
        self.version = version
        self.dir = CACHE_DIR / "jpwiki" / version
        self._pages = None  # 正規化名 → Wiki のページ名
        self._en_names = None  # チャンピオンID → 英語名

    def _load_index(self):
        if self._pages is not None:
            return
        self.dir.mkdir(parents=True, exist_ok=True)
        old_root = CACHE_DIR / "jpwiki"
        for old in old_root.iterdir():
            if old.is_dir() and old != self.dir:
                for f in old.iterdir():
                    f.unlink()
                old.rmdir()
        index = self.dir / "_index.json"
        if index.exists():
            data = json.loads(index.read_text(encoding="utf-8"))
        else:
            listing = _http_text(f"{JPWIKI}?Champion", headers=JPWIKI_UA)
            pages = sorted({urllib.parse.unquote_plus(html.unescape(p)) for p in
                            re.findall(r'href="[^"]*\?Champion/([^"#&]+)"', listing)})
            en = http_json(f"{DDRAGON}/cdn/{self.version}/data/en_US/champion.json")["data"]
            data = {"pages": pages, "en_names": {cid: c["name"] for cid, c in en.items()}}
            index.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self._pages = {_norm(p): p for p in data["pages"]}
        self._en_names = data["en_names"]

    def _page_for(self, champ_id):
        for key in (self._en_names.get(champ_id, ""), champ_id):
            page = self._pages.get(_norm(key))
            if page:
                return page
        return None

    def get(self, champ_id, spell_names):
        """spell_names: Data Dragon の Q/W/E/R の名前（Wiki のスキルとの対応付けに使う）。"""
        path = self.dir / f"{champ_id}.json"
        if path.exists():
            info = json.loads(path.read_text(encoding="utf-8"))
            if "spells" in info:  # 旧版のキャッシュ（パッシブのみ）は取り直す
                return info
        self._load_index()
        page = self._page_for(champ_id)
        if not page:
            return None
        url = JPWIKI + "?" + urllib.parse.quote(f"Champion/{page}", safe="/")
        info = parse_wiki_skills(_http_text(url, headers=JPWIKI_UA), spell_names)
        if not info:
            return None
        info["url"] = url
        path.write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
        return info


# --- LCU (LoL クライアント) ---------------------------------------------------
class Lcu:
    """lockfile から接続情報を読み、クライアントの API を叩く。"""

    def __init__(self):
        self.lol_dir = DEFAULT_LOL_DIR
        self._last_lookup = 0.0

    def _find_lol_dir(self):
        # 既定パス以外にインストールされている場合、起動中プロセスから探す（重いので30秒に1回）
        if time.time() - self._last_lookup < 30:
            return
        self._last_lookup = time.time()
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "(Get-CimInstance Win32_Process -Filter \"name='LeagueClientUx.exe'\").ExecutablePath"],
                capture_output=True, text=True, timeout=10,
                creationflags=NO_WINDOW).stdout.strip()
            if out:
                self.lol_dir = Path(out.splitlines()[0]).parent
        except Exception:
            pass

    def _credentials(self):
        lockfile = self.lol_dir / "lockfile"
        if not lockfile.exists():
            self._find_lol_dir()
            lockfile = self.lol_dir / "lockfile"
            if not lockfile.exists():
                return None
        parts = lockfile.read_text().split(":")
        return parts[2], parts[3]

    def get(self, path):
        """クライアント未起動なら None。"""
        cred = self._credentials()
        if not cred:
            return None
        port, password = cred
        auth = base64.b64encode(f"riot:{password}".encode()).decode()
        return http_json(f"https://127.0.0.1:{port}{path}", timeout=2, context=_LOCAL_SSL,
                         headers={"Authorization": f"Basic {auth}"})


# --- 敵リストの抽出 -----------------------------------------------------------
def resolve_champion(player, by_id_lower, by_name):
    raw = player.get("rawChampionName", "")
    prefix = "game_character_displayname_"
    if raw.startswith(prefix):
        c = by_id_lower.get(raw[len(prefix):].lower())
        if c:
            return c
    name = player.get("championName", "")
    return by_name.get(name) or by_id_lower.get(name.lower().replace(" ", "").replace("'", ""))


def kana_fold(text):
    """検索用にひらがなをカタカナへ、英字を小文字へ揃える（「あーり」「ahri」でアーリに当たる）。"""
    return "".join(chr(ord(c) + 0x60) if "ぁ" <= c <= "ゖ" else c
                   for c in text).lower().replace(" ", "").replace("・", "")


def self_key(champ_id):
    """自分のカードの開閉状態のキー。ミラーマッチでも敵カード（チャンピオンID）と区別する。"""
    return f"me:{champ_id}"


def ally_key(champ_id):
    """味方のカードの開閉状態のキー（敵と同じチャンピオンでも区別する）。"""
    return f"ally:{champ_id}"


def player_id(p):
    return p.get("riotId") or p.get("summonerName") or ""


def sort_enemies(enemies, my_pos):
    """enemies: [(champ or None, position, fallback_name)]。対面→ロール順に並べる。"""
    def key(e):
        pos = e[1]
        lane = 0 if my_pos and pos == my_pos else 1
        order = POSITION_ORDER.index(pos) if pos in POSITION_ORDER else len(POSITION_ORDER)
        return (lane, order)
    return sorted(enemies, key=key)


def enemies_from_game(game, by_id_lower, by_name):
    """Live Client の allgamedata から (自分のposition, 敵リスト, 自分, 味方リスト)。

    自分は (champ, position, fallback_name)。見つからなければ None。味方リストに自分は含めない。
    """
    players = game.get("allPlayers", [])
    active = game.get("activePlayer", {})
    me_ids = {active.get("riotId"), active.get("summonerName")} - {None, ""}
    me = next((p for p in players if player_id(p) in me_ids or p.get("summonerName") in me_ids), None)
    my_team = me["team"] if me else "ORDER"
    my_pos = (me or {}).get("position", "")
    enemies = [(resolve_champion(p, by_id_lower, by_name), p.get("position", ""),
                p.get("championName", "?"))
               for p in players if p.get("team") != my_team]
    mine = ((resolve_champion(me, by_id_lower, by_name), my_pos, me.get("championName", "?"))
            if me else None)
    allies = [(resolve_champion(p, by_id_lower, by_name), p.get("position", ""),
               p.get("championName", "?"))
              for p in players if p.get("team") == my_team and p is not me]
    return my_pos, sort_enemies(enemies, my_pos), mine, sort_enemies(allies, None)


def enemies_from_champ_select(session, by_key):
    """LCU の champ-select session から (自分のposition, 公開済みの敵リスト, 敵の人数, 自分, 味方リスト)。

    自分は (champ, position, name)。ピック確定前はホバー中のチャンピオン、未選択なら None。
    味方リストも同じく（ホバー中を含む）。選んでいない味方と自分は含めない。
    """
    me = next((p for p in session.get("myTeam", [])
               if p.get("cellId") == session.get("localPlayerCellId")), {})
    my_pos = LCU_POSITION.get(me.get("assignedPosition", ""), "")
    their = session.get("theirTeam", [])
    enemies = []
    for p in their:
        champ = by_key.get(str(p.get("championId", 0)))
        if champ:
            enemies.append((champ, LCU_POSITION.get(p.get("assignedPosition", ""), ""), champ["name"]))
    def picked(p):
        return (by_key.get(str(p.get("championId") or 0))
                or by_key.get(str(p.get("championPickIntent") or 0)))
    my_champ = picked(me)
    mine = (my_champ, my_pos, my_champ["name"]) if my_champ else None
    allies = [(c, LCU_POSITION.get(p.get("assignedPosition", ""), ""), c["name"])
              for p in session.get("myTeam", []) if p is not me and (c := picked(p))]
    return my_pos, sort_enemies(enemies, my_pos), len(their), mine, sort_enemies(allies, None)


# --- 常駐・スタートアップ登録 ---------------------------------------------------
def acquire_single_instance():
    """二重起動防止（常駐・通常のウィンドウどちらも）。取得できたソケットを返す（プロセス終了まで保持）。
    このソケットは、後から起動したほうが「ウィンドウを出して」と伝える窓口にもなる。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", SINGLE_INSTANCE_PORT))
        s.listen(4)
        return s
    except OSError:
        s.close()
        return None


def notify_running_instance():
    """起動中のほうにウィンドウを前に出すよう伝える（伝えられなくても何もしない）。"""
    try:
        with socket.create_connection(("127.0.0.1", SINGLE_INSTANCE_PORT), timeout=1) as s:
            s.sendall(b"show")
    except OSError:
        pass


def load_settings():
    try:
        return {**DEFAULT_SETTINGS, **json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))}
    except Exception:
        return dict(DEFAULT_SETTINGS)


def save_settings(settings):
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_PATH.write_text(json.dumps(settings, ensure_ascii=False), encoding="utf-8")


def resident_command():
    """常駐モードで起動するための (実行ファイル, 引数文字列)。"""
    if FROZEN:
        return Path(sys.executable), "--resident"
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.exists():
        pythonw = Path(sys.executable)
    return pythonw, f'"{Path(__file__).resolve()}" --resident'


def is_startup_registered():
    return STARTUP_LINK.exists()


def is_resident_running():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", SINGLE_INSTANCE_PORT)) == 0


def start_resident():
    if is_resident_running():
        return
    exe, args = resident_command()
    subprocess.Popen(f'"{exe}" {args}', cwd=APP_DIR, creationflags=NO_WINDOW,
                     close_fds=True)


def install_startup():
    exe, args = resident_command()
    ps = (
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:LINK);"
        "$s.TargetPath = $env:TARGET; $s.Arguments = $env:ARGS;"
        "$s.WorkingDirectory = $env:WORKDIR; $s.Save()"
    )
    env = dict(os.environ, LINK=str(STARTUP_LINK), TARGET=str(exe), ARGS=args,
               WORKDIR=str(APP_DIR))
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], env=env, check=True,
                   creationflags=NO_WINDOW)
    return f"スタートアップに登録しました: {STARTUP_LINK}"


def uninstall_startup():
    if STARTUP_LINK.exists():
        STARTUP_LINK.unlink()
        return "スタートアップ登録を解除しました。"
    return "スタートアップには登録されていません。"


class TrayIcon:
    """通知領域（タスクバー右下）のアイコン。外部ライブラリなしで Win32 API を直接使う。

    専用スレッドで隠しウィンドウとメッセージループを動かし、左クリックで on_show、
    右クリックメニューの「表示」「終了」で on_show / on_quit を呼ぶ（呼ばれるのはこのスレッド）。
    """
    WM_TRAY = 0x8000 + 1  # WM_APP + 1
    CMD_SHOW, CMD_QUIT = 1, 2

    def __init__(self, tooltip, on_show, on_quit):
        self.tooltip = tooltip
        self.on_show = on_show
        self.on_quit = on_quit
        self.hwnd = None
        self.nid = None
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        import ctypes
        from ctypes import wintypes as wt
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        LRESULT = wt.LPARAM
        WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

        class WNDCLASSW(ctypes.Structure):
            _fields_ = [("style", wt.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                        ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE),
                        ("hIcon", wt.HICON), ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH),
                        ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR)]

        class NOTIFYICONDATAW(ctypes.Structure):
            _fields_ = [("cbSize", wt.DWORD), ("hWnd", wt.HWND), ("uID", wt.UINT),
                        ("uFlags", wt.UINT), ("uCallbackMessage", wt.UINT), ("hIcon", wt.HICON),
                        ("szTip", wt.WCHAR * 128), ("dwState", wt.DWORD), ("dwStateMask", wt.DWORD),
                        ("szInfo", wt.WCHAR * 256), ("uVersion", wt.UINT),
                        ("szInfoTitle", wt.WCHAR * 64), ("dwInfoFlags", wt.DWORD),
                        ("guidItem", ctypes.c_byte * 16), ("hBalloonIcon", wt.HICON)]

        user32.DefWindowProcW.restype = LRESULT
        user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        user32.CreateWindowExW.restype = wt.HWND
        user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int,
                                           ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND,
                                           wt.HMENU, wt.HINSTANCE, wt.LPVOID]
        user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
        user32.CreatePopupMenu.restype = wt.HMENU
        user32.AppendMenuW.argtypes = [wt.HMENU, wt.UINT, ctypes.c_size_t, wt.LPCWSTR]
        user32.SetMenuDefaultItem.argtypes = [wt.HMENU, wt.UINT, wt.UINT]
        user32.TrackPopupMenu.argtypes = [wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int,
                                          ctypes.c_int, wt.HWND, wt.LPVOID]
        user32.DestroyMenu.argtypes = [wt.HMENU]
        user32.SetForegroundWindow.argtypes = [wt.HWND]
        user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
        user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
        user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
        user32.LoadIconW.restype = wt.HICON
        user32.LoadIconW.argtypes = [wt.HINSTANCE, wt.LPVOID]
        user32.RegisterWindowMessageW.argtypes = [wt.LPCWSTR]
        shell32.ExtractIconW.restype = wt.HICON
        shell32.ExtractIconW.argtypes = [wt.HINSTANCE, wt.LPCWSTR, wt.UINT]
        shell32.Shell_NotifyIconW.argtypes = [wt.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
        kernel32.GetModuleHandleW.restype = wt.HMODULE
        kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]

        NIM_ADD, NIM_DELETE = 0, 2
        NIF_MESSAGE, NIF_ICON, NIF_TIP = 1, 2, 4
        WM_DESTROY, WM_CLOSE, WM_NULL = 0x0002, 0x0010, 0x0000
        WM_LBUTTONUP, WM_RBUTTONUP = 0x0202, 0x0205
        MF_STRING, MF_SEPARATOR = 0x0000, 0x0800
        TPM_RIGHTBUTTON, TPM_RETURNCMD = 0x0002, 0x0100
        taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")  # エクスプローラー再起動時

        def show_menu(hwnd):
            menu = user32.CreatePopupMenu()
            user32.AppendMenuW(menu, MF_STRING, self.CMD_SHOW, "表示")
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(menu, MF_STRING, self.CMD_QUIT, "終了")
            user32.SetMenuDefaultItem(menu, self.CMD_SHOW, 0)
            pt = wt.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(hwnd)  # これがないとメニュー外クリックで閉じない
            cmd = user32.TrackPopupMenu(menu, TPM_RIGHTBUTTON | TPM_RETURNCMD, pt.x, pt.y, 0,
                                        hwnd, None)
            user32.PostMessageW(hwnd, WM_NULL, 0, 0)
            user32.DestroyMenu(menu)
            if cmd == self.CMD_SHOW:
                self.on_show()
            elif cmd == self.CMD_QUIT:
                self.on_quit()

        def wndproc(hwnd, msg, wparam, lparam):
            if msg == self.WM_TRAY:
                event = lparam & 0xFFFF
                if event == WM_LBUTTONUP:
                    self.on_show()
                elif event == WM_RBUTTONUP:
                    show_menu(hwnd)
                return 0
            if msg == taskbar_created and self.nid is not None:
                shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(self.nid))
                return 0
            if msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc = WNDPROC(wndproc)  # GC されないよう保持
        hinst = kernel32.GetModuleHandleW(None)
        wc = WNDCLASSW(lpfnWndProc=self._wndproc, hInstance=hinst,
                       lpszClassName="LoL_CT_Tool_Tray")
        user32.RegisterClassW(ctypes.byref(wc))
        hwnd = user32.CreateWindowExW(0, wc.lpszClassName, "LoL_CT_Tool_Tray", 0, 0, 0, 0, 0,
                                      None, None, hinst, None)
        if not hwnd:
            return
        # exe（または python）自身のアイコンを使う。取れなければ Windows 既定のアプリアイコン
        icon = shell32.ExtractIconW(hinst, sys.executable, 0)
        if not icon or icon == 1:
            icon = user32.LoadIconW(None, ctypes.c_void_p(32512))  # IDI_APPLICATION
        nid = NOTIFYICONDATAW(cbSize=ctypes.sizeof(NOTIFYICONDATAW), hWnd=hwnd, uID=1,
                              uFlags=NIF_MESSAGE | NIF_ICON | NIF_TIP,
                              uCallbackMessage=self.WM_TRAY, hIcon=icon, szTip=self.tooltip[:127])
        self._shell32, self._user32 = shell32, user32
        self._NIM_DELETE, self._WM_CLOSE = NIM_DELETE, WM_CLOSE
        self.nid, self.hwnd = nid, hwnd
        shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))

        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    def stop(self):
        """アイコンを消す（プロセス終了前に呼ぶ。呼ばないと終了後もアイコンが残って見える）。"""
        if self.nid is None:
            return
        import ctypes
        self._shell32.Shell_NotifyIconW(self._NIM_DELETE, ctypes.byref(self.nid))
        self.nid = None
        self._user32.PostMessageW(self.hwnd, self._WM_CLOSE, 0, 0)


# --- UI -----------------------------------------------------------------------
class App:
    def __init__(self, root, mock_path=None, resident=False, lock=None):
        self.root = root
        self.mock_path = mock_path
        self.resident = resident
        self.lock = lock  # 二重起動防止のソケット（後から起動されたほうからの合図もここで受ける）
        self.settings = load_settings()
        self.lcu = Lcu()
        self.champs = None
        self.by_id_lower = {}
        self.by_name = {}
        self.by_key = {}
        self.jpwiki = None
        self.passives = {}  # チャンピオンID → JP Wiki のパッシブ情報（取得失敗は None）
        self.passive_requests = queue.Queue()
        self.passive_pending = set()
        self.version = "?"
        self.last_signature = None
        self.last_render = None  # (enemies, my_pos, mine, allies) パッシブ取得後の再描画用
        self.collapsed_cards = set()  # 折りたたんだチャンピオンID（既定は展開）
        self.expanded_passives = set()  # 説明文を開いたパッシブ（既定は折りたたみ）
        self.expanded_spells = set()  # 説明文を開いたスキル（(カードのキー, "Q") の組）
        self.defaults_applied = set()  # 対面判明時の既定（対面以外は閉じる）を適用済みのID
        self.results = queue.Queue()
        self.polling = False
        self.visible = True
        self.dismissed = False  # 常駐時、ユーザーが閉じたら次の試合まで出さない
        self.pinned = False  # 常駐時、トレイから開いたら試合外でも×で閉じるまで出しておく
        self.tray = None
        self.updated_to = None  # 更新済みのバージョン（同じ起動中に二重に差し替えない）
        self.game_time = -1  # 前回ポーリング時の試合時間（秒）。試合外は -1
        self.announced = set()  # この試合で読み上げ済みの節目（VOICE_TIMES の秒数）
        self.voice_gen = 0  # 試合が変わるたびに増やす（前の試合で予約した読み上げを無効にする）
        self.voice_queue = queue.Queue()  # 読み上げ待ちの文（重ならないよう1件ずつ読む）
        self.compare_mode = False  # 試合外の見比べ欄を表示中か（ピックが始まったら消す）
        self.compare_cards = None  # 見比べ欄のカードを並べる Frame

        root.title(f"LoL 敵スキルCD一覧 v{VERSION_LABEL}")
        # 画面に収まる高さにする（タスクバー分を空ける）
        height = min(780, root.winfo_screenheight() - 90)
        width = (min(TWO_COLUMN_WIDTH, root.winfo_screenwidth() - 40)
                 if self.settings["two_columns"] else 720)
        root.geometry(f"{width}x{height}")
        root.configure(bg=BG)
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        # 見比べ欄の入力欄（ttk.Combobox）を暗い配色にする。既定テーマは入力欄の色を変えられない
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("Dark.TCombobox", fieldbackground=CARD_BG, background=CARD_BG,
                        foreground=FG, arrowcolor=FG, bordercolor=SUB, lightcolor=CARD_BG,
                        darkcolor=CARD_BG, insertcolor=FG, selectbackground=CARD_HL,
                        selectforeground=FG)
        style.map("Dark.TCombobox", background=[("active", CARD_HL), ("pressed", CARD_HL)],
                  fieldbackground=[("readonly", CARD_BG), ("focus", CARD_BG)],
                  foreground=[("readonly", FG)])
        root.option_add("*TCombobox*Listbox.background", CARD_BG)
        root.option_add("*TCombobox*Listbox.foreground", FG)
        root.option_add("*TCombobox*Listbox.selectBackground", CARD_HL)
        root.option_add("*TCombobox*Listbox.font", ("Yu Gothic UI", 10))

        top = tk.Frame(root, bg=BG)
        top.pack(fill="x", padx=10, pady=(8, 2))
        self.status = tk.Label(top, text="データ読み込み中…", bg=BG, fg=SUB,
                               anchor="w", font=("Yu Gothic UI", 10))
        self.status.pack(side="left", fill="x", expand=True)
        if resident:
            tk.Button(top, text="終了", command=self._quit, bg=CARD_BG, fg=FG, relief="flat",
                      activebackground=CARD_HL, activeforeground=FG).pack(side="right")
        bar = tk.Frame(root, bg=BG)
        bar.pack(fill="x", padx=10)
        tk.Label(bar, text="※ 秒・ランク順の基本CD（ヘイスト等は未反映）",
                 bg=BG, fg=SUB, anchor="w", font=("Yu Gothic UI", 9)).pack(side="left")
        # スキルの並びの切り替え（並び方を図にしたアイコン）
        tk.Label(bar, text="並び:", bg=BG, fg=SUB,
                 font=("Yu Gothic UI", 9)).pack(side="left", padx=(8, 2))
        self.layout_icons = {}
        for layout, tip, cells in SPELL_LAYOUTS:
            icon = tk.Canvas(bar, width=26, height=22, bg=CARD_BG, highlightthickness=1,
                             cursor="hand2")
            icon.pack(side="left", padx=1)
            icon.bind("<Button-1>", lambda e, l=layout: self._set_layout(l))
            icon.bind("<Enter>", lambda e, t=tip: self._flash(f"スキルの並び: {t}"))
            self.layout_icons[layout] = (icon, cells)
        self._draw_layout_icons()
        btn = dict(bg=CARD_BG, fg=FG, relief="flat", activebackground=CARD_HL,
                   activeforeground=FG, font=("Yu Gothic UI", 9), padx=5, pady=0)
        # 右から順に並ぶので逆順で追加
        for text, kwargs in [("P説明を閉じる", {"passives": False}), ("P説明を開く", {"passives": True}),
                             ("全員たたむ", {"cards": False}), ("全員ひらく", {"cards": True})]:
            tk.Button(bar, text=text, command=lambda k=kwargs: self._set_all(**k),
                      **btn).pack(side="right", padx=(4, 0))

        opts = tk.Frame(root, bg=BG)
        opts.pack(fill="x", padx=6)
        check = dict(bg=BG, fg=FG, selectcolor=CARD_BG, activebackground=BG,
                     activeforeground=FG, font=("Yu Gothic UI", 9))
        self.autostart_var = tk.BooleanVar(value=is_startup_registered())
        tk.Checkbutton(opts, text="Windows起動時に自動で常駐", variable=self.autostart_var,
                       command=self._toggle_autostart, **check).pack(side="left")
        self.client_var = tk.BooleanVar(value=self.settings["show_on"] == "client")
        tk.Checkbutton(opts, text="クライアント起動時から表示（常駐時）", variable=self.client_var,
                       command=self._toggle_show_on, **check).pack(side="left")
        self.minsec_var = tk.BooleanVar(value=self.settings["summoner_minsec"])
        tk.Checkbutton(opts, text="スペルCDを分:秒で", variable=self.minsec_var,
                       command=self._toggle_minsec, **check).pack(side="left")
        self.timer_minsec_var = tk.BooleanVar(value=self.settings["timer_minsec"])
        tk.Checkbutton(opts, text="バフ・アイテムを分:秒で", variable=self.timer_minsec_var,
                       command=self._toggle_timer_minsec, **check).pack(side="left")
        # 2段目: タイマー音声（左）と更新の確認（右）。1段に並べると幅に収まらない
        opts = tk.Frame(root, bg=BG)
        opts.pack(fill="x", padx=6)
        self.voice_var = tk.BooleanVar(value=self.settings["timer_voice"])
        tk.Checkbutton(opts, text="タイマー音声", variable=self.voice_var,
                       command=self._toggle_voice, **check).pack(side="left")
        self.advance_var = tk.StringVar(value=f"{self.settings['voice_advance']:.1f}")
        advance = tk.Spinbox(opts, from_=0.0, to=VOICE_ADVANCE_MAX, increment=0.1, format="%.1f",
                             width=4, textvariable=self.advance_var, command=self._set_voice_advance,
                             bg=CARD_BG, fg=FG, buttonbackground=CARD_BG, insertbackground=FG,
                             relief="flat", font=("Consolas", 9))
        advance.pack(side="left")
        advance.bind("<Return>", lambda e: self._set_voice_advance())
        advance.bind("<FocusOut>", lambda e: self._set_voice_advance())
        tk.Label(opts, text="秒早く", bg=BG, fg=SUB,
                 font=("Yu Gothic UI", 9)).pack(side="left", padx=(2, 0))
        self.ten_var = tk.BooleanVar(value=self.settings["ten_mode"])
        tk.Checkbutton(opts, text="10体表示（味方も）", variable=self.ten_var,
                       command=self._toggle_ten_mode, **check).pack(side="left", padx=(8, 0))
        self.two_var = tk.BooleanVar(value=self.settings["two_columns"])
        tk.Checkbutton(opts, text="2列表示", variable=self.two_var,
                       command=self._toggle_two_columns, **check).pack(side="left")
        labels = dict(UPDATE_DAY_CHOICES)
        self.update_var = tk.StringVar(
            value=labels.get(self.settings["update_days"], f"{self.settings['update_days']}日ごと"))
        menu = tk.OptionMenu(opts, self.update_var, *labels.values(),
                             command=self._set_update_days)
        menu.configure(bg=CARD_BG, fg=FG, activebackground=CARD_HL, activeforeground=FG,
                       relief="flat", highlightthickness=0, font=("Yu Gothic UI", 9), pady=0)
        menu["menu"].configure(bg=CARD_BG, fg=FG, font=("Yu Gothic UI", 9))
        self.check_btn = tk.Button(opts, text="今すぐ確認", command=self._check_update_now,
                                   bg=CARD_BG, fg=FG, relief="flat", activebackground=CARD_HL,
                                   activeforeground=FG, font=("Yu Gothic UI", 9), padx=5, pady=0)
        self.check_btn.pack(side="right", padx=(4, 0))
        menu.pack(side="right")
        tk.Label(opts, text="更新の確認:", bg=BG, fg=SUB,
                 font=("Yu Gothic UI", 9)).pack(side="right")

        # サモナースペルCD一覧（スクロールしない固定表示）
        self.summ_frame = tk.Frame(root, bg=CARD_BG)
        self.summ_frame.pack(fill="x", padx=10, pady=(4, 0))
        self.summ_icons = []  # PhotoImage の参照を保持（GC で消えないように）
        self.summoners = []  # 表示の切り替えで作り直すため load_summoners の結果を保持
        self.timer_frame = tk.Frame(root, bg=CARD_BG)
        self.timer_frame.pack(fill="x", padx=10, pady=(4, 0))
        self._build_timer_bar()

        container = tk.Frame(root, bg=BG)
        container.pack(fill="both", expand=True, padx=6, pady=6)
        self.canvas = tk.Canvas(container, bg=BG, highlightthickness=0)
        sb = tk.Scrollbar(container, orient="vertical", command=self.canvas.yview)
        self.inner = tk.Frame(self.canvas, bg=BG)
        self.inner.bind("<Configure>",
                        lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.inner_id = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.bind("<Configure>",
                         lambda e: self.canvas.itemconfigure(self.inner_id, width=e.width))
        self.canvas.configure(yscrollcommand=sb.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        # 見比べ欄の候補リスト（popdown）上のホイールは候補のスクロールに使う
        root.bind_all("<MouseWheel>",
                      lambda e: "popdown" not in str(e.widget)
                      and self.canvas.yview_scroll(int(-e.delta / 120), "units"))

        if resident:
            self._set_visible(False)
            self.tray = TrayIcon(f"LoL 敵スキルCD一覧 v{VERSION_LABEL}（常駐中）",
                                 on_show=lambda: self.results.put(("tray_show", None)),
                                 on_quit=lambda: self.results.put(("tray_quit", None)))

        if lock:
            threading.Thread(target=self._listen_instances, daemon=True).start()
        threading.Thread(target=self._load_data, daemon=True).start()
        threading.Thread(target=self._voice_worker, daemon=True).start()
        threading.Thread(target=update_worker, daemon=True,
                         args=(lambda v: self.results.put(("updated", v)),)).start()
        self.root.after(100, self._drain)

    # --- window control --------------------------------------------------
    def _set_visible(self, visible):
        if visible == self.visible:
            return
        self.visible = visible
        if visible:
            self.root.deiconify()
            self.root.lift()
        else:
            self.root.withdraw()

    def _on_close(self):
        if self.resident:
            self.dismissed = True
            self.pinned = False
            self._set_visible(False)
        else:
            self._quit()

    def _quit(self):
        if self.tray:
            self.tray.stop()
        self.root.destroy()
        # 通常のウィンドウを閉じたとき、自動起動が有効なら常駐に引き継ぐ（同時には動かさない）
        if not self.resident and self.lock and is_startup_registered():
            self.lock.close()
            self.lock = None
            start_resident()

    def _listen_instances(self):
        """後から起動されたほうからの「ウィンドウを出して」を受けて、自分のウィンドウを前に出す。"""
        while True:
            try:
                conn, _ = self.lock.accept()
            except OSError:
                return  # ソケットを閉じた（終了時）
            with conn:
                conn.settimeout(1)
                try:
                    if conn.recv(16) == b"show":
                        self.results.put(("tray_show", None))
                except OSError:
                    pass

    def _toggle_autostart(self):
        try:
            if self.autostart_var.get():
                install_startup()
                if self.resident:
                    self._flash("自動起動を有効にしました")
                else:  # 同時に2つ動かさないよう、常駐はこのウィンドウを閉じたときに始める
                    self._flash("自動起動を有効にしました（このウィンドウを閉じると常駐を開始）")
            else:
                uninstall_startup()
                self._flash("自動起動を解除しました")
        except Exception as e:
            self.autostart_var.set(is_startup_registered())
            self._flash(f"設定に失敗しました: {e}")

    def _set_update_days(self, label):
        days = next(d for d, l in UPDATE_DAY_CHOICES if l == label)
        self.settings = {**load_settings(), "update_days": days}
        save_settings(self.settings)
        self._flash(f"更新の確認: {label}")

    def _check_update_now(self):
        if not FROZEN or VERSION == "dev":
            self._flash("開発版（exe 以外）のため更新の確認はできません")
            return
        if self.updated_to:
            self._flash(f"{self.updated_to} に更新済みです（次回起動から反映）")
            return
        self.check_btn.configure(state="disabled")
        self._flash("更新を確認中…")

        def work():
            try:
                latest = apply_update()
                LAST_UPDATE_CHECK_PATH.parent.mkdir(parents=True, exist_ok=True)
                LAST_UPDATE_CHECK_PATH.write_text(str(time.time()))
                self.results.put(("check_done", latest))
            except Exception as e:
                self.results.put(("check_error", str(e)))
        threading.Thread(target=work, daemon=True).start()

    def _toggle_show_on(self):
        self.settings["show_on"] = "client" if self.client_var.get() else "champselect"
        save_settings(self.settings)

    def _toggle_minsec(self):
        self.settings = {**load_settings(), "summoner_minsec": self.minsec_var.get()}
        save_settings(self.settings)
        self._build_summoner_bar(self.summoners)

    def _toggle_timer_minsec(self):
        self.settings = {**load_settings(), "timer_minsec": self.timer_minsec_var.get()}
        save_settings(self.settings)
        self._build_timer_bar()

    def _toggle_two_columns(self):
        two = self.two_var.get()
        self.settings = {**load_settings(), "two_columns": two}
        save_settings(self.settings)
        if two and self.root.winfo_width() < TWO_COLUMN_WIDTH:
            # 720px のままだと1枚が狭すぎるので、画面に収まる範囲で横に広げる
            width = min(TWO_COLUMN_WIDTH, self.root.winfo_screenwidth() - 40)
            self.root.geometry(f"{width}x{self.root.winfo_height()}")
            self.root.update_idletasks()
        self._flash("2列表示: " + ("オン" if two else "オフ"))
        self._rerender()

    def _card_wrap(self):
        """説明文などの折り返し幅（px）。2列表示のときはカード1枚の幅に合わせる。"""
        width = self.canvas.winfo_width()
        if width < 100:  # まだ表示前
            width = self.root.winfo_width() - 30
        if self.settings["two_columns"]:
            width //= 2
        return max(240, width - 90)

    def _card_area(self):
        """カードを並べる Frame。2列表示は grid で並べるので、見出しとは別の Frame にする。"""
        area = tk.Frame(self.inner, bg=BG)
        area.pack(fill="x")
        area.columnconfigure((0, 1), weight=1, uniform="card")
        return area

    def _toggle_ten_mode(self):
        self.settings = {**load_settings(), "ten_mode": self.ten_var.get()}
        save_settings(self.settings)
        self._flash("10体表示: " + ("オン（試合中・ピック画面は味方も表示、試合外は10体まで選択）"
                                    if self.ten_var.get() else "オフ"))
        if self.compare_mode:
            self._show_compare()  # 見比べ欄の枠の数を変える
        else:
            self._rerender()

    def _toggle_voice(self):
        self.settings = {**load_settings(), "timer_voice": self.voice_var.get()}
        save_settings(self.settings)
        self._flash("タイマー音声: " + ("オン（" + "・".join(elapsed_text(m).replace("経過", "") for m in VOICE_MARKS)
                                       + " と、その1分半前に読み上げ）" if self.voice_var.get() else "オフ"))

    def _set_voice_advance(self):
        """入力された秒数を 0.0〜VOICE_ADVANCE_MAX に収めて保存（数値でなければ元に戻す）。"""
        try:
            sec = min(max(round(float(self.advance_var.get()), 1), 0.0), VOICE_ADVANCE_MAX)
        except ValueError:
            sec = load_settings()["voice_advance"]
        self.advance_var.set(f"{sec:.1f}")
        if sec != load_settings()["voice_advance"]:
            self.settings = {**load_settings(), "voice_advance": sec}
            save_settings(self.settings)
            self._flash(f"タイマー音声: 節目の {sec:.1f} 秒前に読み上げ")

    def _voice_worker(self):
        while True:
            text = self.voice_queue.get()
            try:
                speak(text)
            except Exception:
                pass  # 音声合成が使えない環境でも本体は動かす

    def _announce_time(self, game):
        """試合時間が節目を越えたら読み上げる（タイマー音声がオンのときだけ）。

        設定の秒数（voice_advance）だけ早めた時刻で判定する。ポーリング間隔（POLL_MS）より
        細かく合わせるため、次のポーリングまでに来る節目はその時刻に予約して読む。
        """
        now = (game.get("gameData") or {}).get("gameTime")
        if now is None:
            return
        if now < self.game_time:  # 時間が戻った = 別の試合
            self.announced.clear()
            self.voice_gen += 1
        # 設定はファイルから読み直す（別プロセスのウィンドウでの変更を常駐側にも反映）
        advance = load_settings()["voice_advance"]
        prev = self.game_time + advance if self.game_time >= 0 else -1
        self.game_time = now
        now += advance
        self._speak_lines(due_voice_lines(prev, now, self.announced))
        gen = self.voice_gen
        for sec, text in VOICE_TIMES:
            if sec not in self.announced and now < sec <= now + POLL_MS / 1000:
                self.root.after(int((sec - now) * 1000),
                                lambda s=sec, t=text: gen == self.voice_gen
                                and s not in self.announced and self._speak_lines([(s, t)]))

    def _speak_lines(self, lines):
        if not lines:
            return
        self.announced.update(sec for sec, _ in lines)
        # 二重起動しない（main の acquire_single_instance）ので、読み上げるのは常に自分だけ
        if not load_settings()["timer_voice"]:
            return
        for _, text in lines:
            self.voice_queue.put(text)

    def _draw_layout_icons(self):
        """各アイコンにマスの並びを描き、選択中のものを金色で強調する。"""
        for layout, (icon, cells) in self.layout_icons.items():
            selected = layout == self.settings["spell_layout"]
            color = GOLD if selected else SUB
            icon.configure(highlightbackground=GOLD if selected else CARD_BG,
                           highlightcolor=GOLD if selected else CARD_BG)
            icon.delete("all")
            cols = max(c for c, _ in cells) + 1
            rows = max(r for _, r in cells) + 1
            cw, ch = 20 / cols, 16 / rows  # 余白を除いた描画領域 20×16 を等分
            for c, r in cells:
                x, y = 4 + c * cw, 4 + r * ch
                icon.create_rectangle(x, y, x + cw - 2, y + ch - 2, fill=color, outline="")

    def _set_layout(self, layout):
        self.settings = {**load_settings(), "spell_layout": layout}
        save_settings(self.settings)
        self._draw_layout_icons()
        self._rerender()

    def _flash(self, msg):
        self.status.configure(text=msg)

    # --- background work -------------------------------------------------
    def _load_data(self):
        try:
            version, champs = load_champion_data()
            self.results.put(("data", (version, champs)))
        except Exception as e:
            self.results.put(("data_error", str(e)))
            return
        try:
            self.results.put(("summoners", load_summoners(version)))
        except Exception:
            pass  # 取れなくても本体は動かす

    def _build_summoner_bar(self, spells):
        for w in self.summ_frame.winfo_children():
            w.destroy()
        self.summ_icons = []
        self.summoners = spells
        minsec = self.settings["summoner_minsec"]
        for col, (sid, name, cd, sub, icon_path) in enumerate(spells):
            self.summ_frame.columnconfigure(col, weight=1, uniform="summ")
            cell = tk.Frame(self.summ_frame, bg=CARD_BG)
            cell.grid(row=0, column=col, sticky="n", pady=4)
            try:
                img = tk.PhotoImage(file=str(icon_path)).subsample(2)  # 64px → 32px
                self.summ_icons.append(img)
                tk.Label(cell, image=img, bg=CARD_BG).pack()
            except tk.TclError:
                pass
            tk.Label(cell, text=name, bg=CARD_BG, fg=FG, font=("Yu Gothic UI", 8)).pack()
            # '5:30→4:00' は1行だと列幅が広がり、狭いウィンドウで右の列が切れるので2行に分ける
            cd_text = (minsec_text(cd) if minsec else cd).replace("→", "→\n")
            tk.Label(cell, text=cd_text, bg=CARD_BG, fg=GOLD, pady=0,
                     font=("Consolas", 10, "bold")).pack()
            if sub:
                tk.Label(cell, text=sub, bg=CARD_BG, fg=SUB, pady=0,
                         font=("Yu Gothic UI", 7)).pack()

    def _build_timer_bar(self):
        frame = self.timer_frame
        for w in frame.winfo_children():
            w.destroy()
        minsec = self.settings["timer_minsec"]
        for col, (name, value, sub) in enumerate(TIMERS):
            if minsec and ":" not in value:
                value, sub = minsec_text(value), sub.replace("(秒)", "")
            frame.columnconfigure(col, weight=1, uniform="timer")
            cell = tk.Frame(frame, bg=CARD_BG)
            cell.grid(row=0, column=col, sticky="n", pady=4)
            tk.Label(cell, text=name, bg=CARD_BG, fg=FG, font=("Yu Gothic UI", 8)).pack()
            tk.Label(cell, text=value, bg=CARD_BG, fg=GOLD, pady=0,
                     font=("Consolas", 10, "bold")).pack()
            tk.Label(cell, text=sub, bg=CARD_BG, fg=SUB, pady=0,
                     font=("Yu Gothic UI", 7)).pack()

    def _passive_worker(self):
        """敵チャンピオンのパッシブを1件ずつ JP Wiki から取得（サイトに負荷をかけないよう直列）。"""
        while True:
            champ_id = self.passive_requests.get()
            try:
                info = self.jpwiki.get(champ_id, [s["name"] for s in self.champs[champ_id]["spells"]])
            except Exception:
                info = None  # Wiki に繋がらなくても本体は動かす（公式の説明文で代替）
            self.results.put(("passive", (champ_id, info)))
            time.sleep(0.5)

    def _fetch_state(self):
        """('game', allgamedata) / ('champselect', session) / ('client', phase) / ('none', None)"""
        try:
            if self.mock_path:
                game = json.loads(Path(self.mock_path).read_text(encoding="utf-8"))
                self.results.put(("state", ("game", game)))
                return
            try:
                self.results.put(("state", ("game", http_json(LIVE_URL, timeout=2,
                                                               context=_LOCAL_SSL))))
                return
            except Exception:
                pass
            phase = self.lcu.get("/lol-gameflow/v1/gameflow-phase")
            if phase is None:
                self.results.put(("state", ("none", None)))
            elif phase == "ChampSelect":
                session = self.lcu.get("/lol-champ-select/v1/session")
                self.results.put(("state", ("champselect", session)))
            else:
                self.results.put(("state", ("client", phase)))
        except Exception:
            self.results.put(("state", ("none", None)))

    def _schedule_poll(self):
        if not self.polling:
            self.polling = True
            threading.Thread(target=self._fetch_state, daemon=True).start()

    # --- UI thread -------------------------------------------------------
    def _drain(self):
        try:
            while True:
                kind, payload = self.results.get_nowait()
                if kind == "data":
                    self.version, self.champs = payload
                    self.by_id_lower = {k.lower(): c for k, c in self.champs.items()}
                    self.by_name = {c["name"]: c for c in self.champs.values()}
                    self.by_key = {c["key"]: c for c in self.champs.values()}
                    if self.jpwiki is None:
                        self.jpwiki = JpWikiPassives(self.version)
                        threading.Thread(target=self._passive_worker, daemon=True).start()
                    self._set_status("試合待機中…")
                    self._schedule_poll()
                elif kind == "tray_show":
                    self.dismissed = False
                    self.pinned = True
                    self._set_visible(True)
                    self.root.deiconify()  # 最小化・背面にあるときも前に出す
                    self.root.lift()
                    self.root.focus_force()
                elif kind == "tray_quit":
                    self._quit()
                    return
                elif kind == "summoners":
                    self._build_summoner_bar(payload)
                elif kind == "updated":
                    self.updated_to = payload
                    self.root.title(f"LoL 敵スキルCD一覧 v{VERSION}（{payload} に更新済み・次回起動から反映）")
                elif kind == "check_done":
                    self.check_btn.configure(state="normal")
                    if payload:
                        self.results.put(("updated", payload))
                        self._flash(f"{payload} に更新しました（次回起動から反映）")
                    else:
                        self._flash(f"最新版です（v{VERSION}）")
                elif kind == "check_error":
                    self.check_btn.configure(state="normal")
                    self._flash(f"更新の確認に失敗しました: {payload}")
                elif kind == "passive":
                    champ_id, info = payload
                    self.passive_pending.discard(champ_id)
                    self.passives[champ_id] = info
                    self._rerender()  # 表示中のカードに反映
                elif kind == "data_error":
                    self._set_status(f"Data Dragon の取得に失敗: {payload}（10秒後に再試行）")
                    self.root.after(10000, lambda: threading.Thread(
                        target=self._load_data, daemon=True).start())
                elif kind == "state":
                    self.polling = False
                    self._apply_state(*payload)
                    self.root.after(POLL_MS, self._schedule_poll)
        except queue.Empty:
            pass
        self.root.after(100, self._drain)

    def _apply_state(self, kind, payload):
        if kind == "game":
            self._announce_time(payload)
            my_pos, enemies, mine, allies = enemies_from_game(payload, self.by_id_lower, self.by_name)
            if not enemies:
                self._set_status("試合中（敵プレイヤー情報なし）")
            else:
                self._set_status(f"試合中  |  敵 {len(enemies)} 人"
                                 + (f"  味方 {len(allies) + bool(mine)} 人"
                                    if self.settings["ten_mode"] else ""))
                self._render(enemies, my_pos, mine, allies)
            active = True
        elif kind == "champselect":
            my_pos, enemies, total, mine, allies = enemies_from_champ_select(payload or {}, self.by_key)
            self._set_status(f"ピック画面  |  敵 {len(enemies)}/{total} 人公開"
                             + ("（試合開始時に全員表示）" if len(enemies) < total else ""))
            self._render(enemies, my_pos, mine, allies)
            active = True
        else:
            self.game_time = -1
            self.announced.clear()
            self.voice_gen += 1
            if self.last_signature is not None:
                self.last_signature = None
                self.last_render = None
                # 試合が終わったら開閉状態をリセット
                self.collapsed_cards.clear()
                self.expanded_passives.clear()
                self.expanded_spells.clear()
                self.defaults_applied.clear()
                self._clear()
            if not self.compare_mode:  # 試合外はチャンピオンを2体選んで見比べられるようにする
                self._show_compare()
            if kind == "client":
                self._set_status(f"クライアント起動中（{payload}）…ピック画面で敵を表示します")
            else:
                self._set_status("LoL 未起動 / 試合待機中…")
            if self.resident:
                self.settings = load_settings()  # 通常ウィンドウ側での設定変更を反映
            active = kind == "client" and (self.settings["show_on"] == "client"
                                           or payload in SHOW_PHASES)

        if self.resident:
            if not active:
                self.dismissed = False  # 試合が終わったらリセット
            self._set_visible((active and not self.dismissed) or self.pinned)

    def _set_status(self, msg):
        self.status.configure(text=f"パッチ {self.version}  |  {msg}")

    def _clear(self):
        for w in self.inner.winfo_children():
            w.destroy()

    def _render(self, enemies, my_pos, mine=None, allies=()):
        """allies は常に受け取っておき、10体表示のときだけ自分の下に並べる（切り替えてすぐ反映するため）。"""
        shown_allies = list(allies) if self.settings["ten_mode"] else []
        signature = (my_pos, tuple((c["id"] if c else name, pos) for c, pos, name in enemies),
                     ((mine[0]["id"] if mine[0] else mine[2]) if mine else None),
                     tuple((c["id"] if c else name, pos) for c, pos, name in shown_allies))
        if signature == self.last_signature:
            return
        self.last_signature = signature
        self.last_render = (enemies, my_pos, mine, allies)
        # 味方は既定でたたむ（10人ぶん開くと長くなりすぎる。各チャンピオン初回のみ）
        for champ, _, _ in shown_allies:
            if champ and ally_key(champ["id"]) not in self.defaults_applied:
                self.defaults_applied.add(ally_key(champ["id"]))
                self.collapsed_cards.add(ally_key(champ["id"]))
        self.compare_mode = False  # ピックが始まったら見比べ欄は消す（下の _clear で消える）
        self.compare_cards = None
        # 対面が分かっていれば対面だけ開き、他は閉じる（各チャンピオン初回のみ。手動の開閉は尊重）
        if my_pos and any(pos == my_pos for _, pos, _ in enemies):
            for champ, pos, _ in enemies:
                if champ and champ["id"] not in self.defaults_applied:
                    self.defaults_applied.add(champ["id"])
                    if pos != my_pos:
                        self.collapsed_cards.add(champ["id"])
        for champ, _, _ in list(enemies) + shown_allies + ([mine] if mine else []):
            if champ and champ["id"] not in self.passives and champ["id"] not in self.passive_pending:
                self.passive_pending.add(champ["id"])
                self.passive_requests.put(champ["id"])
        self._clear()
        if shown_allies or (self.settings["ten_mode"] and mine):
            self._section_label(f"味方 {len(shown_allies) + bool(mine)} 人")
        area = self._card_area()
        if mine:  # 自分のチャンピオンを一番上に
            self._add_card(*mine, False, is_self=True, parent=area)
        for champ, pos, name in shown_allies:
            self._add_card(champ, pos, name, False, is_ally=True, parent=area)
        if self.settings["ten_mode"]:
            self._section_label(f"敵 {len(enemies)} 人")
        area = self._card_area()  # 敵は自分・味方とは別の行から並べる
        for champ, pos, name in enemies:
            self._add_card(champ, pos, name, bool(my_pos) and pos == my_pos, parent=area)

    def _section_label(self, text):
        """10体表示で味方・敵の並びの区切りに出す見出し。"""
        tk.Label(self.inner, text=text, bg=BG, fg=SUB, anchor="w",
                 font=("Yu Gothic UI", 9, "bold")).pack(fill="x", padx=6, pady=(4, 0))

    # --- 試合外の見比べ ---------------------------------------------------
    def _show_compare(self):
        """チャンピオンを選ぶ欄（通常2つ、10体表示は10）と、選んだチャンピオンのカードを表示する。"""
        if not self.champs:
            return
        self._clear()
        self.compare_mode = True
        names = sorted(self.by_name)
        bar = tk.Frame(self.inner, bg=BG)
        bar.pack(fill="x", padx=4, pady=(2, 4))
        tk.Label(bar, text="見比べ（試合外のみ・ピックが始まると消えます）  名前の一部を入力して Enter / ▼で一覧",
                 bg=BG, fg=SUB, anchor="w", font=("Yu Gothic UI", 9)
                 ).grid(row=0, column=0, columnspan=2, sticky="w")
        for col in (0, 1):
            bar.columnconfigure(col, weight=1, uniform="cmp")
        for slot, cid in enumerate(self._compare_ids()):  # 2列で並べる（10枠なら 2×5）
            champ = self.champs.get(cid)
            var = tk.StringVar(value=champ["name"] if champ else "")
            box = ttk.Combobox(bar, textvariable=var, values=names, style="Dark.TCombobox",
                               font=("Yu Gothic UI", 10), height=15)
            box.grid(row=1 + slot // 2, column=slot % 2, sticky="ew", pady=1,
                     padx=(0, 6) if slot % 2 == 0 else 0)
            box.bind("<KeyRelease>", lambda e, b=box, v=var: self._filter_compare(e, b, v))
            box.bind("<Return>", lambda e, s=slot, b=box, v=var: self._pick_compare(s, b, v))
            box.bind("<<ComboboxSelected>>",
                     lambda e, s=slot, b=box, v=var: self._pick_compare(s, b, v))
        self.compare_cards = self._card_area()
        self._render_compare_cards()

    def _match_names(self, text):
        """入力を含むチャンピオン名（ひらがな・英語名でも可）。空なら全員。"""
        query = kana_fold(text)
        return [n for n in sorted(self.by_name) if not query or query in kana_fold(n)
                or query in self.by_name[n]["id"].lower()]

    def _filter_compare(self, event, box, var):
        if event.keysym in ("Return", "Up", "Down", "Escape", "Tab"):
            return
        box["values"] = self._match_names(var.get())

    def _pick_compare(self, slot, box, var):
        text = var.get().strip()
        champ = None
        if text:  # 完全一致がなければ候補の先頭
            matches = self._match_names(text)
            champ = self.by_name.get(text) or (self.by_name[matches[0]] if matches else None)
        var.set(champ["name"] if champ else "")
        box["values"] = sorted(self.by_name)
        box.selection_clear()
        # 10枠ぶん保存する（10体表示を切っても3体目以降は残しておく）
        ids = (list(load_settings().get("compare") or []) + [""] * COMPARE_SLOTS_TEN)[:COMPARE_SLOTS_TEN]
        ids[slot] = champ["id"] if champ else ""
        self.settings = {**load_settings(), "compare": ids}
        save_settings(self.settings)
        if champ:
            self.collapsed_cards.discard(champ["id"])  # 選んだチャンピオンは開いて見せる
        self._render_compare_cards()

    def _compare_ids(self):
        """見比べ欄の各枠のチャンピオンID（通常2枠、10体表示は10枠。未選択は ""）。"""
        n = COMPARE_SLOTS_TEN if self.settings["ten_mode"] else 2
        return (list(self.settings.get("compare") or []) + [""] * n)[:n]

    def _compare_champs(self):
        return [c for c in (self.champs.get(cid) for cid in self._compare_ids()) if c]

    def _render_compare_cards(self):
        if not self.compare_cards:
            return
        for w in self.compare_cards.winfo_children():
            w.destroy()
        for champ in self._compare_champs():
            if champ["id"] not in self.passives and champ["id"] not in self.passive_pending:
                self.passive_pending.add(champ["id"])
                self.passive_requests.put(champ["id"])
            self._add_card(champ, "", champ["name"], False, parent=self.compare_cards)

    def _rerender(self):
        if self.compare_mode:
            self._render_compare_cards()
        elif self.last_render:
            self.last_signature = None
            self._render(*self.last_render)

    def _toggle(self, ids, cid):
        ids.symmetric_difference_update({cid})
        self._rerender()

    def _set_all(self, cards=None, passives=None):
        """表示中の全チャンピオンについて、カード/パッシブの開閉をまとめて切り替える。"""
        enemies, _, mine, allies = self.last_render or ([], None, None, [])
        ids = {c["id"] for c, _, _ in enemies if c}
        if self.settings["ten_mode"]:
            ids |= {ally_key(c["id"]) for c, _, _ in allies if c}
        if self.compare_mode:
            ids = {c["id"] for c in self._compare_champs()}
        if mine and mine[0]:
            ids.add(self_key(mine[0]["id"]))
        if cards is not None:
            self.collapsed_cards = set() if cards else set(ids)
        if passives is not None:
            self.expanded_passives = set(ids) if passives else set()
        self._rerender()

    def _add_card(self, champ, position, fallback_name, is_lane, is_self=False, parent=None,
                  is_ally=False):
        bg = CARD_ME if is_self or is_ally else CARD_HL if is_lane else CARD_BG
        parent = parent or self.inner
        card = tk.Frame(parent, bg=bg, highlightthickness=2 if is_lane or is_self else 0,
                        highlightbackground=ME_FG if is_self else GOLD)
        two = self.settings["two_columns"] and parent is not self.inner
        if two:  # 左→右、上→下の順に2列で並べる（同じ行のカードは高さを揃える）
            n = len(parent.grid_slaves())
            card.grid(row=n // 2, column=n % 2, sticky="nsew", padx=2, pady=2)
        else:
            card.pack(fill="x", padx=4, pady=2)
        wrap = self._card_wrap()

        pos = POSITION_LABEL.get(position, "")
        name = champ["name"] if champ else fallback_name
        cid = champ["id"] if champ else None
        # 開閉状態のキー（自分・味方は敵と同じチャンピオンでも区別する）
        key = (self_key(cid) if is_self else ally_key(cid) if is_ally else cid) if cid else cid
        card_open = key not in self.collapsed_cards
        header = f"{'▼' if card_open else '▶'} {name}"
        if pos:
            header += f"  [{pos}]"
        if is_lane:
            header += "  ★対面"
        if is_self:
            header += "  （自分）"
        if is_ally:
            header += "  （味方）"
        head_row = tk.Frame(card, bg=bg)
        head_row.pack(fill="x", padx=8, pady=(2, 0))
        head = tk.Label(head_row, text=header, bg=bg,
                        fg=ME_FG if is_self or is_ally else GOLD if is_lane else FG, anchor="w",
                        cursor="hand2", font=("Yu Gothic UI", 11, "bold"))
        head.pack(side="left", fill="x", expand=True)

        if not champ:
            tk.Label(card, text="チャンピオンデータが見つかりません", bg=bg, fg=SUB,
                     anchor="w").pack(fill="x", padx=8, pady=(0, 6))
            return
        head.bind("<Button-1>", lambda e: self._toggle(self.collapsed_cards, key))
        tk.Label(head_row, text=f"{attack_range_text(champ)}  MS {round(champ['stats']['movespeed'])}",
                 bg=bg, fg=SUB, font=("Yu Gothic UI", 9)).pack(side="right")

        # P: JP Wiki の説明文をそのまま表示（取得できなければ Data Dragon の公式説明文）
        if cid not in self.passives:
            passive_name, passive_text = champ["passive"]["name"], "JP Wiki から取得中…"
        elif self.passives[cid]:
            passive_name, passive_text = self.passives[cid]["name"], self.passives[cid]["text"]
        else:
            passive_name = champ["passive"]["name"]
            passive_text = html_to_text(champ["passive"]["description"]) + "\n（公式の説明文）"
        passive_cd = passive_cd_summary(passive_text)
        passive_range = PASSIVE_RANGE.get(cid, "")

        if not card_open:
            # 折りたたみ時は全スキルのCDを1行に要約（ランク1→最大ランク）。射程があれば括弧で添える
            parts = []
            if passive_cd or passive_range:
                parts.append(f"P {passive_cd}({passive_range})" if passive_cd and passive_range
                             else f"P {passive_cd or passive_range}")
            # スキルのキーは key と別名にする（key はクリック時に参照する開閉状態のキー）
            for label, _, _, cd, spell_range, (base_key, _) in spell_entries(champ):
                part = f"{label} {cd_range(cd)}"
                repeat = ammo_repeat(cid, base_key)
                if repeat is not None:
                    part += f" 連{repeat}"
                parts.append(f"{part}({spell_range})" if spell_range else part)
            summary = tk.Label(card, text="   ".join(parts), bg=bg, fg=PASSIVE_FG, anchor="w",
                               justify="left", wraplength=wrap + 40, cursor="hand2",
                               font=("Consolas", 10))
            summary.pack(fill="x", padx=(28, 8), pady=(0, 4))
            summary.bind("<Button-1>", lambda e: self._toggle(self.collapsed_cards, key))
            return

        grid = tk.Frame(card, bg=bg)
        grid.pack(fill="x", padx=8, pady=(0, 3))
        layout = self.settings["spell_layout"]
        if layout == "row":
            # 列: [キー, 名前/CD] × 4（Q W E R を横一列。CDは名前の下）
            for c in (1, 3, 5, 7):
                grid.columnconfigure(c, weight=1, uniform="name")
            last_col = 7
        elif layout == "column":
            # 列: [キー, 名前, CD]（Q / W / E / R を縦に1行ずつ）
            grid.columnconfigure(1, weight=1)
            last_col = 2
        else:
            # 列: [キー, 名前, CD] × 2（Q W / E R の2×2配置）。名前列を伸ばしてCDを右寄せ
            # CD列は最長の値に合わせた固定幅、名前列は均等にして、全カードで列位置を揃える
            # 2列表示はカードが狭いので CD 列を詰める（長い CD はその分だけ広がる）
            cd_width = tkfont.Font(family="Consolas", size=10).measure("0" * (14 if two else 21))
            for c in (1, 4):
                grid.columnconfigure(c, weight=1, uniform="name")
            for c in (2, 5):
                grid.columnconfigure(c, minsize=cd_width)
            last_col = 5

        passive_open = key in self.expanded_passives
        tk.Label(grid, text="P", bg=bg, fg=KEY_FG, width=2, pady=0,
                 font=("Consolas", 10, "bold")).grid(row=0, column=0, sticky="nw")
        p_head = f"{passive_name}  {passive_range}" if passive_range else passive_name
        p_name = tk.Label(grid, text=f"{p_head}  {'▼' if passive_open else '▶ 説明を表示'}",
                          bg=bg, fg=FG, anchor="w", cursor="hand2", pady=0,
                          font=("Yu Gothic UI", 9))
        p_name.grid(row=0, column=1, columnspan=last_col - 1, sticky="w", padx=(2, 8))
        p_name.bind("<Button-1>", lambda e: self._toggle(self.expanded_passives, key))
        tk.Label(grid, text=passive_cd or "", bg=bg, fg=FG, anchor="e", pady=0,
                 font=("Consolas", 10)).grid(row=0, column=last_col, sticky="e")
        if passive_open:
            # Tk は半角スペースで優先的に改行するため、日本語文中では折り返しが不自然になる
            tk.Label(grid, text=passive_text.replace(" ", " "), bg=bg, fg=PASSIVE_FG,
                     anchor="w", justify="left",
                     wraplength=wrap, font=("Yu Gothic UI", 9)
                     ).grid(row=1, column=1, columnspan=last_col, sticky="w", padx=(2, 8), pady=(0, 4))

        # Q/W/E/R も名前をクリックで JP Wiki の説明文を開閉（取得できなければ公式の説明文）
        wiki_spells = (self.passives.get(cid) or {}).get("spells", {})
        # レク＝サイなど2形態のスキルは Q1/Q2 の2行（横4列では同じ列に上下で並べる）
        for i, (label, skey, spell_name, cd, spell_range, (base_key, form)) in enumerate(
                spell_entries(champ)):
            spell = champ["spells"][SPELL_KEYS.index(base_key)]
            cd_text = cd if cd and cd != "0" else "—"
            repeat = ammo_repeat(cid, base_key)
            if repeat is not None:  # チャージが溜まる時間の後ろに連続で使うときの CD
                cd_text += f" 連{repeat}"
            spell_open = (key, skey) in self.expanded_spells
            key_label = tk.Label(grid, text=label, bg=bg, fg=KEY_FG, width=2, pady=0,
                                 cursor="hand2", font=("Consolas", 10, "bold"))
            name_text = f"{spell_name}  {spell_range}" if spell_range else spell_name
            name_label = tk.Label(grid, text=f"{name_text} {'▼' if spell_open else '▶'}", bg=bg,
                                  fg=FG, anchor="w", pady=0, cursor="hand2", font=("Yu Gothic UI", 9))
            for w in (key_label, name_label):
                w.bind("<Button-1>", lambda e, s=skey: self._toggle(self.expanded_spells, (key, s)))
            cd_label = tk.Label(grid, text=cd_text, bg=bg, fg=FG, anchor="w" if layout == "row" else "e",
                                pady=0, font=("Consolas", 10))
            # 説明文は開いたスキルの行の下（2×2 は2つ並んだ行の下、横4列は全スキルの下）に出す
            if layout == "row":
                col, sub = SPELL_KEYS.index(base_key) * 2, form or 0
                key_label.grid(row=2 + sub * 2, column=col, sticky="w")
                name_label.grid(row=2 + sub * 2, column=col + 1, sticky="w", padx=(2, 6))
                cd_label.grid(row=3 + sub * 2, column=col + 1, sticky="w", padx=(2, 6))
                text_row = 6 + i
            elif layout == "column":
                key_label.grid(row=2 + i * 2, column=0, sticky="w")
                name_label.grid(row=2 + i * 2, column=1, sticky="w", padx=(2, 6))
                cd_label.grid(row=2 + i * 2, column=2, sticky="e")
                text_row = 3 + i * 2
            else:
                row, col = 2 + (i // 2) * 3, (i % 2) * 3
                key_label.grid(row=row, column=col, sticky="w")
                name_label.grid(row=row, column=col + 1, sticky="w", padx=(2, 6))
                cd_label.grid(row=row, column=col + 2, sticky="e",
                              padx=(0, 14 if col == 0 else 0))
                text_row = row + 1 + i % 2
            if spell_open:
                if base_key in wiki_spells:
                    title, text = wiki_spells[base_key]["name"], wiki_spells[base_key]["text"]
                    if form is not None:  # 形態ごとの説明だけを出す（先頭行が「名前 (潜伏)」）
                        second = SPLIT_FORMS[cid][1][base_key][1][0]
                        part = split_wiki_text(text, second)[form]
                        title, text = (part.split("\n", 1) + [""])[:2] if part != text else (title, text)
                elif cid not in self.passives:
                    title, text = spell["name"], "JP Wiki から取得中…"
                else:
                    title = spell["name"]
                    text = html_to_text(spell.get("description", "")) + "\n（公式の説明文）"
                tk.Label(grid, text=f"[{label}] {title}\n{text}".replace(" ", " "), bg=bg,
                         fg=PASSIVE_FG, anchor="w", justify="left", wraplength=wrap,
                         font=("Yu Gothic UI", 9)
                         ).grid(row=text_row, column=1, columnspan=last_col, sticky="w",
                                padx=(2, 8), pady=(0, 4))


def main():
    ap = argparse.ArgumentParser(description="LoL 敵スキルCD一覧ツール")
    ap.add_argument("--mock", help="allgamedata 形式のJSONファイルを読み込んで表示（テスト用）")
    ap.add_argument("--resident", action="store_true",
                    help="常駐モード: 普段は非表示、ピック画面/試合中に自動表示")
    ap.add_argument("--show-on", choices=["champselect", "client"],
                    help="常駐時に表示するタイミングを設定して保存（champselect=ピック画面から）")
    ap.add_argument("--update-days", type=int, metavar="N",
                    help="N日ごとに新バージョンを確認するよう設定して保存（0=確認しない、既定7）")
    ap.add_argument("--install-startup", action="store_true",
                    help="Windows ログイン時に常駐モードで起動するよう登録")
    ap.add_argument("--uninstall-startup", action="store_true", help="スタートアップ登録を解除")
    args = ap.parse_args()

    if args.show_on:
        save_settings({**load_settings(), "show_on": args.show_on})
    if args.update_days is not None:
        save_settings({**load_settings(), "update_days": max(0, args.update_days)})
    if args.install_startup:
        print(install_startup())
        return
    if args.uninstall_startup:
        print(uninstall_startup())
        return

    # 二重起動しない。既に動いていれば（常駐中も含む）そちらのウィンドウを前に出して終わる。
    # 常駐として起動されたとき（ログイン時など）は、何も出さずに終わる
    lock = acquire_single_instance()
    if lock is None:
        if not args.resident:
            notify_running_instance()
        return
    root = tk.Tk()
    App(root, mock_path=args.mock, resident=args.resident, lock=lock)
    root.mainloop()


if __name__ == "__main__":
    main()
