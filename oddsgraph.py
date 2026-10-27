# Live odds mode: a line graph of Kalshi's "who wins" prices for one NFL game, from shortly
# before kickoff until now, with each team's line in its color. The game is picked on the control
# page, or "auto" follows the favorite team's game, then any live game, then the next one up.
# Kalshi's market data and ESPN's scoreboard are both public, so no account is needed.
import json
import os
import re
import threading
import time
from datetime import datetime, timezone

import requests

import frame

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
SERIES = "KXNFLGAME"
ESPN_SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"
KALSHI_TO_ESPN = {"JAC": "JAX", "WAS": "WSH"}   # every other team code is the same
EVENT_TICKER = re.compile(r"KXNFLGAME-[0-9A-Z]{7,20}")
REFRESH_SECONDS = 20          # price history while the mode is on screen
EVENTS_MAX_AGE = 300          # the list of games
PREGAME_SECONDS = 30 * 60     # graph starts this long before kickoff
PREVIEW_SECONDS = 6 * 3600    # before kickoff, show this much of the run-up
GRAPH_TOP, GRAPH_BOTTOM = 9, 31


def team_color(team):
    # ESPN's team color, brightened so it shows on the LEDs (dark teams use their second color)
    def parse(hex_color):
        try:
            return tuple(int(hex_color[i:i + 2], 16) for i in (0, 2, 4))
        except (TypeError, ValueError):
            return None
    color = parse(team.get("color"))
    if color is None or max(color) < 70:
        color = parse(team.get("alternateColor")) or (200, 200, 200)
    peak = max(color) or 1
    return tuple(min(255, int(c * 255 / peak)) for c in color) if peak < 200 else color


def price_of(candle):
    # The middle of the bid and ask at the end of the minute, or the last trade
    def dollars(side):
        value = (candle.get(side) or {}).get("close_dollars")
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    bid, ask = dollars("yes_bid"), dollars("yes_ask")
    if bid is not None and ask is not None and ask > 0:
        return (bid + ask) / 2
    return dollars("price")


class OddsGraph:
    def __init__(self, path, get_favorite, is_active, fonts, on_pick=None):
        self.path = path
        self.get_favorite = get_favorite    # favorite team's ESPN code, or ""
        self.is_active = is_active          # whether the mode is on screen
        self.fonts = fonts
        self.on_pick = on_pick              # called after a game is picked, to show the mode
        self.lock = threading.RLock()
        self.choice = "auto"
        self._load()
        self.events = {}                    # event ticker -> game info and current prices
        self.events_at = 0.0
        self.espn = {}                      # "AWAY@HOME" -> ESPN game (state, score, kickoff, colors)
        self.showing = None                 # event ticker on the graph
        self.history = {}                   # team code -> [(unix time, probability)]
        self.history_at = 0.0
        self.error = ""
        self.wakeup = threading.Event()
        threading.Thread(target=self._loop, name="odds", daemon=True).start()

    # ---- picking a game ----
    def pick(self, choice):
        if choice != "auto" and not (isinstance(choice, str) and EVENT_TICKER.fullmatch(choice)):
            return "Pick one of the games"
        with self.lock:
            self._refresh_events_if_old()
            if choice != "auto" and choice not in self.events:
                return "That game isn't on Kalshi"
            self.choice = choice
            self._save()
        self.wakeup.set()
        if self.on_pick:
            self.on_pick()
        return None

    def state(self):
        with self.lock:
            self._refresh_events_if_old()
            games = sorted(self.events.values(), key=lambda e: e["kickoff"] or "9999")
            return {"choice": self.choice, "showing": self.showing,
                    "events": [{k: e[k] for k in ("ticker", "label", "away", "home", "kickoff", "state", "prices")}
                               for e in games]}

    # ---- data ----
    def _refresh_events_if_old(self):
        if time.monotonic() - self.events_at < EVENTS_MAX_AGE:
            return
        try:
            self._refresh_espn()
            data = requests.get(f"{KALSHI}/events", params={"series_ticker": SERIES, "status": "open", "limit": 100,
                                                            "with_nested_markets": "true"}, timeout=10)
            data.raise_for_status()
            events = {}
            for event in data.json().get("events", []):
                info = self._event_info(event)
                if info:
                    events[info["ticker"]] = info
            # Keep the game on the graph even after Kalshi closes its market
            if self.showing and self.showing not in events and self.showing in self.events:
                events[self.showing] = self.events[self.showing]
            self.events, self.events_at, self.error = events, time.monotonic(), ""
        except Exception as e:
            self.error = "KALSHI OFFLINE"
            print(f"Odds: couldn't load Kalshi games: {e}")
            self.events_at = time.monotonic() - EVENTS_MAX_AGE + 60  # try again in a minute

    def _event_info(self, event):
        markets = {}
        prices = {}
        raw_codes = {}
        for market in event.get("markets", []):
            code = market.get("ticker", "").rsplit("-", 1)[-1]
            team = KALSHI_TO_ESPN.get(code, code)
            markets[team] = market["ticker"]
            raw_codes[code] = team
            try:
                bid, ask = float(market.get("yes_bid_dollars")), float(market.get("yes_ask_dollars"))
                prices[team] = round((bid + ask) / 2 * 100) if ask > 0 else None
            except (TypeError, ValueError):
                prices[team] = None
        ticker = event.get("event_ticker", "")
        if len(markets) != 2 or not EVENT_TICKER.fullmatch(ticker):
            return None
        # The ticker is the date then the away and home teams, like 26OCT26DALPHI
        teams = ticker.split("-", 1)[1][7:]
        away_code = next((c for c in raw_codes if teams.startswith(c)), next(iter(raw_codes)))
        away = raw_codes[away_code]
        home = next(t for t in markets if t != away)
        espn = self.espn.get(f"{away}@{home}") or {}
        if not espn and f"{home}@{away}" in self.espn:
            away, home = home, away
            espn = self.espn[f"{away}@{home}"]
        return {"ticker": ticker, "label": f"{away} @ {home}", "away": away, "home": home, "markets": markets,
                "prices": prices, "kickoff": espn.get("kickoff", ""), "state": espn.get("state", "pre")}

    def _refresh_espn(self):
        response = requests.get(ESPN_SCOREBOARD, timeout=10)
        response.raise_for_status()
        games = {}
        for event in response.json().get("events", []):
            competition = (event.get("competitions") or [{}])[0]
            sides = {c.get("homeAway"): c for c in competition.get("competitors", [])}
            if "home" not in sides or "away" not in sides:
                continue
            status = event.get("status", {}).get("type", {})
            game = {"kickoff": event.get("date", ""), "state": status.get("state"),
                    "detail": (status.get("shortDetail") or "").upper().replace(" - ", " ")}
            for side in ("away", "home"):
                team = sides[side].get("team", {})
                game[side] = {"abbr": team.get("abbreviation", "?"), "score": sides[side].get("score", ""),
                              "color": team_color(team)}
            games[f"{game['away']['abbr']}@{game['home']['abbr']}"] = game
        self.espn = games
        for info in self.events.values():
            espn = games.get(f"{info['away']}@{info['home']}")
            if espn:
                info["kickoff"], info["state"] = espn["kickoff"], espn["state"]

    def _pick_auto(self):
        # Favorite's live game, any live game, the favorite's next game, then whatever's next
        games = sorted(self.events.values(), key=lambda e: e["kickoff"] or "9999")
        favorite = self.get_favorite()
        has_favorite = lambda e: favorite in (e["away"], e["home"])
        for test in (lambda e: e["state"] == "in" and has_favorite(e), lambda e: e["state"] == "in",
                     lambda e: e["state"] == "pre" and has_favorite(e), lambda e: e["state"] == "pre"):
            match = next((e for e in games if test(e)), None)
            if match:
                return match["ticker"]
        return self.showing if self.showing in self.events else (games[0]["ticker"] if games else None)

    def _refresh_history(self):
        with self.lock:
            self._refresh_events_if_old()
            ticker = self._pick_auto() if self.choice == "auto" else self.choice
            event = self.events.get(ticker)
        if event is None:
            with self.lock:
                self.showing, self.history = None, {}
            return
        self._refresh_espn()
        now = int(time.time())
        kickoff = self._kickoff_ts(event)
        if kickoff and now < kickoff:
            start = now - PREVIEW_SECONDS
        else:
            start = (kickoff - PREGAME_SECONDS) if kickoff else now - 4 * 3600
        history = {}
        for team, market in event["markets"].items():
            response = requests.get(f"{KALSHI}/series/{SERIES}/markets/{market}/candlesticks",
                                    params={"start_ts": start, "end_ts": now, "period_interval": 1}, timeout=10)
            response.raise_for_status()
            points = []
            for candle in response.json().get("candlesticks", []):
                value = price_of(candle)
                if value is not None:
                    points.append((candle.get("end_period_ts", 0), value))
            history[team] = points
        with self.lock:
            if self.showing != ticker:
                print(f"Odds: showing {event['label']}")
            self.showing, self.history, self.history_at, self.error = ticker, history, time.time(), ""
            self.window = (start, now)

    def _kickoff_ts(self, event):
        try:
            return int(datetime.fromisoformat(event["kickoff"].replace("Z", "+00:00")).timestamp())
        except (ValueError, AttributeError):
            return None

    def _loop(self):
        while True:
            if self.is_active():
                try:
                    self._refresh_history()
                except Exception as e:
                    self.error = "KALSHI OFFLINE"
                    print(f"Odds: couldn't load prices: {e}")
            self.wakeup.wait(REFRESH_SECONDS)
            self.wakeup.clear()

    def wake(self):
        # Mode just switched on: load right away
        self.wakeup.set()

    # ---- saving the pick ----
    def _load(self):
        try:
            with open(self.path) as f:
                choice = json.load(f).get("choice")
            if choice == "auto" or (isinstance(choice, str) and EVENT_TICKER.fullmatch(choice)):
                self.choice = choice
        except FileNotFoundError:
            pass
        except Exception as e:
            print(f"Couldn't read {self.path}: {e}")

    def _save(self):
        try:
            with open(self.path + ".tmp", "w") as f:
                json.dump({"choice": self.choice}, f)
            os.replace(self.path + ".tmp", self.path)
        except OSError as e:
            print(f"Couldn't save the odds pick: {e}")

    # ---- drawing on the sign ----
    def draw(self, canvas, t):
        tiny = self.fonts["tiny"]
        canvas.Clear()
        # Read without the lock: a slow download holding it must never freeze the screen
        event = self.events.get(self.showing) if self.showing else None
        history = self.history
        window = getattr(self, "window", None)
        error = self.error
        if event is None or not any(history.values()):
            message = error or ("NO NFL GAMES" if self.events_at and not self.events else "LOADING ODDS")
            width = sum(tiny.CharacterWidth(ord(c)) for c in message)
            frame.DrawText(canvas, tiny, 32 - width // 2, 19, frame.Color(130, 130, 130), message)
            return
        espn = self.espn.get(f"{event['away']}@{event['home']}") or {}
        colors = {}
        for side in ("away", "home"):
            team = event[side]
            colors[team] = (espn.get(side) or {}).get("color") or ((43, 224, 227) if side == "away" else (255, 90, 200))
        if sum(abs(a - b) for a, b in zip(colors[event["away"]], colors[event["home"]])) < 220:
            colors[event["home"]] = (235, 235, 235)  # two similar colors: make one white
        # Top line: each team's chance, alternating with the score during the game
        latest = {team: points[-1][1] for team, points in history.items() if points}
        live = espn.get("state") in ("in", "post")
        if live and int(t / 5) % 2 == 1:
            text = f"{espn['away']['score']}-{espn['home']['score']} {espn.get('detail', '')}"[:16]
            width = sum(tiny.CharacterWidth(ord(c)) for c in text)
            frame.DrawText(canvas, tiny, 32 - width // 2, 6, frame.Color(235, 235, 235), text)
        else:
            for side in ("away", "home"):
                team = event[side]
                pct = f"{round(latest[team] * 100)}%" if team in latest else "--"
                text = f"{team} {pct}" if side == "away" else f"{pct} {team}"
                width = sum(tiny.CharacterWidth(ord(c)) for c in text)
                frame.DrawText(canvas, tiny, 1 if side == "away" else 64 - width, 6, frame.Color(*colors[team]), text)
        # Graph: 50% line, a kickoff marker, then both teams' lines
        start, end = window if window else (0, 1)
        span = max(1, end - start)
        # Zoom in around 50% so a close game still shows its swings (at least 40% to 60%)
        reach = max([abs(v - 0.5) for points in history.values() for _, v in points] + [0.05]) + 0.05
        reach = min(0.5, reach)
        low, high = 0.5 - reach, 0.5 + reach
        to_y = lambda p: GRAPH_BOTTOM - round((min(high, max(low, p)) - low) / (high - low) * (GRAPH_BOTTOM - GRAPH_TOP))
        for x in range(0, 64, 3):
            canvas.SetPixel(x, to_y(0.5), 45, 45, 45)
        kickoff = self._kickoff_ts(event)
        if kickoff and start < kickoff < end:
            kx = round((kickoff - start) / span * 63)
            for y in range(GRAPH_TOP, GRAPH_BOTTOM + 1, 2):
                canvas.SetPixel(kx, y, 45, 45, 45)
        for team, points in history.items():
            color = colors[team]
            columns = {}
            for ts, value in points:
                columns[min(63, max(0, round((ts - start) / span * 63)))] = value
            previous = None
            for x in sorted(columns):
                y = to_y(columns[x])
                if previous is not None:
                    # Join to the last point so the line has no gaps
                    for between in range(min(previous, y), max(previous, y) + 1):
                        canvas.SetPixel(x, between, *color)
                canvas.SetPixel(x, y, *color)
                previous = y
            # The latest value blinks at the end of each line
            if columns and int(t * 2) % 2 == 0:
                last_x = max(columns)
                canvas.SetPixel(last_x, to_y(columns[last_x]), 255, 255, 255)
