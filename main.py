from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import textwrap
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional

import aiosqlite
from dotenv import load_dotenv
from telegram import (
    ChatPermissions,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
    User,
)
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, Forbidden
from telegram.ext import (
    Application,
    CallbackContext,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
DEFAULT_GIF = os.getenv("DEFAULT_GIF", "")
DB_PATH = os.getenv("DB_PATH", "from_mafia.sqlite3")

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("from_mafia_bot")


class Phase(str, Enum):
    REGISTRATION = "registration"
    NIGHT = "night"
    DISCUSSION = "discussion"
    VOTING = "voting"
    ENDED = "ended"


@dataclass
class RoleSpec:
    name: str
    emoji: str
    team: str
    description: str
    can_check: bool = False
    can_box: bool = False
    team_chat: Optional[str] = None
    sees_monsters: bool = False


ROLES: Dict[str, RoleSpec] = {
    "Boyd": RoleSpec(
        "Boyd", "🧭", "town",
        "Գիշերը կարող է ստուգել մեկ խաղացողի դերը կամ գնալ տուփի հետևից։",
        can_check=True, can_box=True, team_chat="sheriffs",
    ),
    "Donna": RoleSpec(
        "Donna", "🛡️", "town",
        "Կազմակերպիչ պաշտպան։ Կարող է պաշտպանել մեկ խաղացողի քվեարկությունից կամ գիշերային խուճապից։",
        can_check=True, team_chat="leaders",
    ),
    "Kristi": RoleSpec(
        "Kristi", "💉", "town",
        "Բուժում է մեկ խաղացողի գիշերը։ Եթե հրեշները նրան ընտրեն, նա կարող է փրկել։",
        can_check=True, team_chat="leaders",
    ),
    "Sara": RoleSpec(
        "Sara", "🕯️", "neutral",
        "Գնում է մեկ խաղացողի մոտ։ Այդ խաղացողը մինչև հաջորդ առավոտ չի կարող գրել կամ քվեարկել։",
        can_check=True,
    ),
    "Tian": RoleSpec(
        "Tian", "🔦", "town",
        "Բոյդի օգնականն է։ Բոյդի մահից հետո կարող է ստուգել խաղացողներին։",
        can_check=True, team_chat="sheriffs",
    ),
    "Monster": RoleSpec(
        "Monster", "👹", "monster",
        "Գիշերը հրեշները միասին ընտրում են զոհին։ Գլխավոր հրեշի ձայնը վճռորոշ է։",
        can_check=False, team_chat="monsters",
    ),
    "Resident": RoleSpec(
        "Resident", "🏠", "town",
        "Հասարակ բնակիչ։ Քվեարկում է ու փորձում է գտնել հրեշներին։",
    ),
}

ROLE_CARDS: Dict[str, str] = {
    "Boyd": "🧭 **Բոյդ**\nԳիշերը ստուգում է կամ ռիսկով գնում է տուփի մոտ։",
    "Donna": "🛡️ **Դոննա**\nՊահում է կարգը ու պաշտպանում է թիմը։",
    "Kristi": "💉 **Քրիստի**\nԲուժում է և փրկում է վտանգի պահին։",
    "Sara": "🕯️ **Սառա**\nԼուռ գալիս է ու արգելափակում է խաղացողին մինչև առավոտ։",
    "Tian": "🔦 **Թիան**\nԲոյդի կողքին է, իսկ նրա մահից հետո ստանձնում է ստուգումը։",
    "Monster": "👹 **Հրեշ**\nԹաքնված որսորդ։ Գիշերը ընտրում է զոհին մյուս հրեշների հետ։",
    "Resident": "🏠 **Բնակիչ**\nԳլխավոր ուժը քվեարկությունն է ու ճիշտ կասկածը։",
}

GROUP_HELP = (
    "🎮 *From Mafia*\n\n"
    "Կոմանդներ՝\n"
    "/create_game — բացել գրանցումը\n"
    "/start_game — սկսել խաղը\n"
    "/stop_game — կանգնեցնել խաղը"
)


def mention_html(user_id: int, tag: str) -> str:
    safe = tag if tag.startswith("@") else f"@{tag}" if tag else str(user_id)
    return safe


def user_tag(user: Dict[str, Any]) -> str:
    username = user.get("username")
    if username:
        return f"@{username}"
    name = user.get("full_name") or str(user.get("user_id"))
    return name


def phase_seconds(phase: Phase) -> int:
    return 60 if phase in {Phase.NIGHT, Phase.VOTING, Phase.DISCUSSION} else 0


class Database:
    def __init__(self, path: str):
        self.path = path

    async def init(self):
        async with aiosqlite.connect(self.path) as db:
            await db.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS players (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    full_name TEXT,
                    games_played INTEGER DEFAULT 0,
                    wins INTEGER DEFAULT 0,
                    money INTEGER DEFAULT 0,
                    survival_points INTEGER DEFAULT 0,
                    rank_name TEXT DEFAULT 'Newbie'
                );
                CREATE TABLE IF NOT EXISTS chat_links (
                    group_id INTEGER,
                    user_id INTEGER,
                    PRIMARY KEY (group_id, user_id)
                );
                """
            )
            await db.commit()

    async def upsert_player(self, user: User):
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                """
                INSERT INTO players (user_id, username, full_name)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username=excluded.username,
                    full_name=excluded.full_name
                """,
                (user.id, user.username, user.full_name),
            )
            await db.commit()

    async def save_link(self, group_id: int, user_id: int):
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                "INSERT OR REPLACE INTO chat_links (group_id, user_id) VALUES (?, ?)",
                (group_id, user_id),
            )
            await db.commit()

    async def get_profile(self, user_id: int) -> Dict[str, Any]:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "SELECT user_id, username, full_name, games_played, wins, money, survival_points, rank_name FROM players WHERE user_id=?",
                (user_id,),
            )
            row = await cur.fetchone()
            if not row:
                return {
                    "games_played": 0,
                    "wins": 0,
                    "money": 0,
                    "survival_points": 0,
                    "rank_name": "Newbie",
                }
            keys = ["user_id", "username", "full_name", "games_played", "wins", "money", "survival_points", "rank_name"]
            return dict(zip(keys, row))

    async def add_game_result(self, user_id: int, won: bool, survived_rounds: int):
        async with aiosqlite.connect(self.path) as db:
            profile = await self.get_profile(user_id)
            games = profile["games_played"] + 1
            wins = profile["wins"] + (1 if won else 0)
            money = profile["money"] + (1 if won else 0)
            survival = profile["survival_points"] + survived_rounds
            rank = self.compute_rank(survival)
            await db.execute(
                """
                UPDATE players
                SET games_played=?, wins=?, money=?, survival_points=?, rank_name=?
                WHERE user_id=?
                """,
                (games, wins, money, survival, rank, user_id),
            )
            await db.commit()

    async def weekly_top(self) -> List[Dict[str, Any]]:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "SELECT username, full_name, wins, survival_points, rank_name FROM players ORDER BY wins DESC, survival_points DESC LIMIT 10"
            )
            rows = await cur.fetchall()
            items = []
            for r in rows:
                items.append({
                    "username": r[0], "full_name": r[1], "wins": r[2], "survival_points": r[3], "rank_name": r[4]
                })
            return items

    @staticmethod
    def compute_rank(points: int) -> str:
        if points >= 40:
            return "Legend"
        if points >= 25:
            return "Master"
        if points >= 15:
            return "Pro"
        if points >= 8:
            return "Skilled"
        return "Newbie"


@dataclass
class GamePlayer:
    user_id: int
    username: Optional[str]
    full_name: str
    role: str = "Resident"
    alive: bool = True
    silenced_until_morning: bool = False
    used_action_night: int = 0
    last_words_used: bool = False
    protected: bool = False
    healed: bool = False

    def tag(self) -> str:
        return f"@{self.username}" if self.username else self.full_name


@dataclass
class GameState:
    chat_id: int
    title: str
    creator_id: int
    phase: Phase = Phase.REGISTRATION
    round_no: int = 0
    players: Dict[int, GamePlayer] = field(default_factory=dict)
    reg_message_id: Optional[int] = None
    phase_message_id: Optional[int] = None
    discussion_message_id: Optional[int] = None
    vote_message_id: Optional[int] = None
    role_sent: bool = False
    actions: Dict[str, Any] = field(default_factory=dict)
    votes: Dict[int, int] = field(default_factory=dict)
    public_log: List[str] = field(default_factory=list)
    monster_leader_id: Optional[int] = None
    game_over: bool = False

    def alive_players(self) -> List[GamePlayer]:
        return [p for p in self.players.values() if p.alive]

    def alive_ids(self) -> List[int]:
        return [p.user_id for p in self.alive_players()]

    def alive_monsters(self) -> List[GamePlayer]:
        return [p for p in self.alive_players() if p.role == "Monster"]

    def town_alive(self) -> List[GamePlayer]:
        return [p for p in self.alive_players() if p.role != "Monster"]

    def get(self, user_id: int) -> Optional[GamePlayer]:
        return self.players.get(user_id)


class FromMafiaBot:
    def __init__(self, db: Database):
        self.db = db
        self.games: Dict[int, GameState] = {}

    async def ensure_private_link(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_chat and update.effective_chat.type == ChatType.PRIVATE and update.effective_user:
            group_id = context.user_data.get("active_group_id")
            if group_id:
                await self.db.save_link(group_id, update.effective_user.id)

    async def start_private(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        await self.db.upsert_player(user)
        if context.args and context.args[0].startswith("g_"):
            group_id = int(context.args[0][2:])
            context.user_data["active_group_id"] = group_id
            await self.db.save_link(group_id, user.id)
        keyboard = [
            [InlineKeyboardButton("🛍️ Խանութ", callback_data="menu:shop"), InlineKeyboardButton("📜 Կանոները", callback_data="menu:rules")],
            [InlineKeyboardButton("🎭 Դերերի մասին", callback_data="menu:roles"), InlineKeyboardButton("🏆 Շաբաթվա լավագույնը", callback_data="menu:weekly")],
            [InlineKeyboardButton("ℹ️ Խաղի մասին", callback_data="menu:about"), InlineKeyboardButton("👤 Պրոֆիլ", callback_data="menu:profile")],
        ]
        text = (
            "🌙 *From Mafia Bot*\n\n"
            "Մութ, կարճ ու գեղեցիկ խաղային մենյու։\n"
            "Սեղմիր կոճակները, տես պրոֆիլդ, դերերը և քո գործողությունները։"
        )
        await update.effective_message.reply_text(text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN)

    async def profile_cmd(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await self.db.upsert_player(update.effective_user)
        profile = await self.db.get_profile(update.effective_user.id)
        txt = (
            f"👤 *Պրոֆիլ*\n\n"
            f"Խաղեր՝ {profile['games_played']}\n"
            f"Հաղթանակներ՝ {profile['wins']}\n"
            f"Փող՝ {profile['money']}\n"
            f"Փորձ՝ {profile['survival_points']}\n"
            f"Ռանկ՝ {profile['rank_name']}"
        )
        await update.effective_message.reply_text(txt, parse_mode=ParseMode.MARKDOWN)

    async def roles_cmd(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        text = "🎭 *Դերեր և նպատակը*\n\n" + "\n\n".join(ROLE_CARDS.values())
        await update.effective_message.reply_text(text, parse_mode=ParseMode.MARKDOWN)

    async def create_game(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat = update.effective_chat
        user = update.effective_user
        if chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
            await update.effective_message.reply_text("Այս կոմանդը աշխատում է միայն խմբում։")
            return
        if chat.id in self.games and not self.games[chat.id].game_over:
            await update.effective_message.reply_text("Արդեն կա ակտիվ խաղ կամ գրանցում։")
            return
        game = GameState(chat_id=chat.id, title=f"{chat.title or 'From Game'}", creator_id=user.id)
        self.games[chat.id] = game
        join_url = f"https://t.me/{context.bot.username}?start=g_{chat.id}"
        keyboard = [
            [InlineKeyboardButton("✅ Մասնակցել", callback_data=f"join:{chat.id}"), InlineKeyboardButton("❌ Դուրս գալ", callback_data=f"leave:{chat.id}")],
            [InlineKeyboardButton("🤖 Բացել բոտը", url=join_url)],
        ]
        text = (
            f"🎮 *{game.title}*\n\n"
            "Գրանցումը բաց է։\n"
            "Մինիմում՝ *4* | Մաքսիմում՝ *40*\n\n"
            "Սեղմիր մասնակցելու համար։"
        )
        msg = await update.effective_message.reply_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=InlineKeyboardMarkup(keyboard))
        game.reg_message_id = msg.message_id
        await self.safe_pin(context, chat.id, msg.message_id)

    async def start_game(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat_id = update.effective_chat.id
        game = self.games.get(chat_id)
        if not game or game.phase != Phase.REGISTRATION:
            await update.effective_message.reply_text("Սկզբում բացիր գրանցումը `/create_game`-ով։", parse_mode=ParseMode.MARKDOWN)
            return
        count = len(game.players)
        if count < 4 or count > 40:
            await update.effective_message.reply_text("Պետք է լինի 4-ից 40 խաղացող։")
            return
        self.assign_roles(game)
        game.phase = Phase.NIGHT
        game.round_no = 1
        await self.open_night(game, context)

    async def stop_game(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat_id = update.effective_chat.id
        game = self.games.get(chat_id)
        if not game:
            await update.effective_message.reply_text("Ակտիվ խաղ չկա։")
            return
        game.phase = Phase.ENDED
        game.game_over = True
        await self.unlock_chat(game, context)
        await update.effective_message.reply_text("🛑 Խաղը կանգնեցվեց։")
        self.games.pop(chat_id, None)

    def assign_roles(self, game: GameState):
        user_ids = list(game.players.keys())
        random.shuffle(user_ids)
        count = len(user_ids)
        roles: List[str] = []
        if count == 4:
            roles = ["Boyd", "Monster", "Resident", "Resident"]
        elif count == 5:
            roles = ["Boyd", "Monster", "Kristi", "Resident", "Resident"]
        elif count <= 7:
            roles = ["Boyd", "Monster", "Kristi", "Sara", "Resident", "Resident", "Resident"][:count]
        elif count <= 9:
            roles = ["Boyd", "Monster", "Monster", "Kristi", "Sara", "Donna", "Resident", "Resident", "Resident"][:count]
        else:
            monsters = max(2, count // 4)
            roles = ["Boyd", "Donna", "Kristi", "Sara", "Tian"]
            roles += ["Monster"] * monsters
            while len(roles) < count:
                roles.append("Resident")
            roles = roles[:count]
        random.shuffle(roles)
        for uid, role in zip(user_ids, roles):
            game.players[uid].role = role
        monsters = [p.user_id for p in game.players.values() if p.role == "Monster"]
        game.monster_leader_id = random.choice(monsters) if monsters else None

    async def open_night(self, game: GameState, context: ContextTypes.DEFAULT_TYPE):
        game.phase = Phase.NIGHT
        game.votes.clear()
        game.actions = {"night": {}, "monster_votes": {}}
        for p in game.players.values():
            p.used_action_night = game.round_no
            p.protected = False
            p.healed = False
        for p in game.players.values():
            p.used_action_night = 0
        await self.restrict_for_phase(game, context)
        if not game.role_sent:
            await self.send_role_cards(game, context)
            game.role_sent = True
        caption = self.render_night_panel(game)
        if DEFAULT_GIF:
            try:
                msg = await context.bot.send_animation(game.chat_id, animation=DEFAULT_GIF, caption=caption, parse_mode=ParseMode.MARKDOWN)
            except Exception:
                msg = await context.bot.send_message(game.chat_id, caption, parse_mode=ParseMode.MARKDOWN)
        else:
            msg = await context.bot.send_message(game.chat_id, caption, parse_mode=ParseMode.MARKDOWN)
        game.phase_message_id = msg.message_id
        await self.safe_pin(context, game.chat_id, msg.message_id)
        await self.announce_actions_open(game, context)
        self.schedule_phase_job(context, game.chat_id, "night_timeout", phase_seconds(Phase.NIGHT), self.night_timeout)

    def render_night_panel(self, game: GameState) -> str:
        players = "\n".join([f"{i+1}. {p.tag()}" for i, p in enumerate(game.alive_players())])
        roles_line = " | ".join([f"{ROLES[r].emoji} {r}" for r in ["Boyd", "Donna", "Kristi", "Sara", "Tian", "Monster", "Resident"]])
        return (
            f"🌙 *Գիշեր {game.round_no}*\n"
            f"_From-ից մի ստվեր կրկին իջավ քաղաքի վրա..._\n\n"
            f"*Խաղի անունը*՝ {game.title}\n\n"
            f"*Մասնակիցներ*\n{players}\n\n"
            f"*Դերերը*\n{roles_line}"
        )

    async def send_role_cards(self, game: GameState, context: ContextTypes.DEFAULT_TYPE):
        for player in game.players.values():
            start_link = f"https://t.me/{context.bot.username}?start=g_{game.chat_id}"
            text = (
                f"🖼️ *Քո դերը*\n\n{ROLE_CARDS[player.role]}\n\n"
                f"{ROLES[player.role].description}"
            )
            keyboard = [[InlineKeyboardButton("🎯 Գործողություն", callback_data=f"open_action:{game.chat_id}"), InlineKeyboardButton("📚 Դերերի մասին", callback_data="menu:roles")],
                        [InlineKeyboardButton("🤖 Բացել բոտը", url=start_link)]]
            try:
                await context.bot.send_message(player.user_id, text, parse_mode=ParseMode.MARKDOWN, reply_markup=InlineKeyboardMarkup(keyboard))
            except Forbidden:
                await context.bot.send_message(game.chat_id, f"⚠️ {player.tag()} չի բացել բոտը, դրա համար private վահանակը չի հասնի։")

    async def announce_actions_open(self, game: GameState, context: ContextTypes.DEFAULT_TYPE):
        for player in game.alive_players():
            spec = ROLES[player.role]
            if player.role == "Tian" and any(p.role == "Boyd" and p.alive for p in game.players.values()):
                # Tian sees role but can only act after Boyd dies.
                continue
            if spec.can_check or spec.can_box or player.role in {"Monster", "Sara", "Kristi", "Donna"}:
                try:
                    await context.bot.send_message(
                        player.user_id,
                        f"🌙 Գիշեր {game.round_no}․ քո գործողության վահանակը բաց է։\nՕգտագործիր /action կամ ներքևի կոճակը։",
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🎯 Բացել գործողությունը", callback_data=f"open_action:{game.chat_id}")]])
                    )
                except Forbidden:
                    pass

    async def action_cmd(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        group_id = context.user_data.get("active_group_id")
        if not group_id or group_id not in self.games:
            await update.effective_message.reply_text("Ակտիվ խաղ չգտա։ Բացիր բոտը խմբից եկած հղումով։")
            return
        game = self.games[group_id]
        player = game.get(update.effective_user.id)
        if not player or not player.alive:
            await update.effective_message.reply_text("Դու հիմա ակտիվ խաղացող չես։")
            return
        await self.send_action_panel(update.effective_user.id, game, context)

    async def send_action_panel(self, user_id: int, game: GameState, context: ContextTypes.DEFAULT_TYPE):
        player = game.get(user_id)
        if not player:
            return
        if game.phase != Phase.NIGHT:
            await context.bot.send_message(user_id, "Գիշեր չէ, հիմա գործողություն չկա։")
            return
        spec = ROLES[player.role]
        keyboard = []
        alive_targets = [p for p in game.alive_players() if p.user_id != user_id]
        if player.used_action_night == game.round_no:
            await context.bot.send_message(user_id, "Դու արդեն քայլ արել ես այս գիշեր։")
            return
        if player.role == "Monster":
            for t in alive_targets:
                keyboard.append([InlineKeyboardButton(f"👹 Սպանել {t.tag()}", callback_data=f"act:kill:{game.chat_id}:{t.user_id}")])
            txt = "👹 Ընտրիր զոհին։ Եթե մի քանի հրեշ կա, բոլորդ կտեսնեք ընտրությունները։"
        elif player.role == "Sara":
            for t in alive_targets:
                keyboard.append([InlineKeyboardButton(f"🕯️ Գնալ {t.tag()} մոտ", callback_data=f"act:sara:{game.chat_id}:{t.user_id}")])
            txt = "🕯️ Ընտրիր մեկ խաղացողի․ նա մինչև մյուս առավոտ չի գրի և չի քվեարկի։"
        elif player.role == "Kristi":
            for t in game.alive_players():
                keyboard.append([InlineKeyboardButton(f"💉 Բուժել {t.tag()}", callback_data=f"act:heal:{game.chat_id}:{t.user_id}")])
            txt = "💉 Ընտրիր, թե ում բուժել այս գիշեր։"
        elif player.role == "Donna":
            for t in game.alive_players():
                keyboard.append([InlineKeyboardButton(f"🛡️ Պաշտպանել {t.tag()}", callback_data=f"act:protect:{game.chat_id}:{t.user_id}")])
            txt = "🛡️ Ընտրիր, թե ում պաշտպանել։"
        else:
            for t in alive_targets:
                if spec.can_check and (player.role != "Tian" or not any(p.role == "Boyd" and p.alive for p in game.players.values())):
                    keyboard.append([InlineKeyboardButton(f"🔍 Ստուգել {t.tag()}", callback_data=f"act:check:{game.chat_id}:{t.user_id}")])
                if spec.can_box:
                    keyboard.append([InlineKeyboardButton(f"📦 Ուղարկել տուփ {t.tag()}", callback_data=f"act:box:{game.chat_id}:{t.user_id}")])
            txt = "🎯 Ընտրիր գործողություն։"
        if not keyboard:
            txt = "Այս փուլում քո դերը գործողություն չունի։"
        await context.bot.send_message(user_id, txt, reply_markup=InlineKeyboardMarkup(keyboard) if keyboard else None)

    async def vote_cmd(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        group_id = context.user_data.get("active_group_id")
        if not group_id or group_id not in self.games:
            await update.effective_message.reply_text("Ակտիվ խաղ չգտա։")
            return
        game = self.games[group_id]
        player = game.get(update.effective_user.id)
        if not player or not player.alive:
            await update.effective_message.reply_text("Դու խաղի մեջ չես։")
            return
        await self.send_vote_panel(update.effective_user.id, game, context)

    async def send_vote_panel(self, user_id: int, game: GameState, context: ContextTypes.DEFAULT_TYPE):
        player = game.get(user_id)
        if game.phase != Phase.VOTING:
            await context.bot.send_message(user_id, "Քվեարկությունը դեռ բաց չէ։")
            return
        if player.silenced_until_morning:
            await context.bot.send_message(user_id, "Սառան եկել էր քեզ մոտ։ Առավոտից առաջ չես կարող քվեարկել։")
            return
        keyboard = []
        for t in game.alive_players():
            if t.user_id != user_id:
                keyboard.append([InlineKeyboardButton(t.tag(), callback_data=f"vote:{game.chat_id}:{t.user_id}")])
        await context.bot.send_message(user_id, "🗳️ Ընտրիր ում դեմ ես քվեարկում։", reply_markup=InlineKeyboardMarkup(keyboard))

    async def handle_join_leave(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        await query.answer()
        cmd, chat_id_str = query.data.split(":")
        chat_id = int(chat_id_str)
        game = self.games.get(chat_id)
        if not game or game.phase != Phase.REGISTRATION:
            await query.edit_message_reply_markup(reply_markup=None)
            return
        user = query.from_user
        await self.db.upsert_player(user)
        context.user_data["active_group_id"] = chat_id
        await self.db.save_link(chat_id, user.id)
        if cmd == "join":
            if user.id in game.players:
                await query.answer("Դու արդեն գրանցված ես։", show_alert=True)
                return
            if len(game.players) >= 40:
                await query.answer("Խաղը լիքն է։", show_alert=True)
                return
            game.players[user.id] = GamePlayer(user.id, user.username, user.full_name)
        else:
            game.players.pop(user.id, None)
        await self.refresh_registration_message(game, context)

    async def refresh_registration_message(self, game: GameState, context: ContextTypes.DEFAULT_TYPE):
        lines = "\n".join([f"{i+1}. {p.tag()}" for i, p in enumerate(game.players.values())]) or "—"
        text = (
            f"🎮 *{game.title}*\n\n"
            f"Գրանցումը բաց է։\n"
            f"Մասնակիցներ՝ *{len(game.players)}*\n\n"
            f"{lines}"
        )
        join_url = f"https://t.me/{context.bot.username}?start=g_{game.chat_id}"
        keyboard = [
            [InlineKeyboardButton("✅ Մասնակցել", callback_data=f"join:{game.chat_id}"), InlineKeyboardButton("❌ Դուրս գալ", callback_data=f"leave:{game.chat_id}")],
            [InlineKeyboardButton("🤖 Բացել բոտը", url=join_url)],
        ]
        try:
            await context.bot.edit_message_text(chat_id=game.chat_id, message_id=game.reg_message_id, text=text, parse_mode=ParseMode.MARKDOWN, reply_markup=InlineKeyboardMarkup(keyboard))
        except BadRequest:
            pass

    async def callback_router(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        data = query.data
        if data.startswith(("join:", "leave:")):
            return await self.handle_join_leave(update, context)
        await query.answer()
        if data.startswith("menu:"):
            return await self.menu_callback(update, context)
        if data.startswith("open_action:"):
            group_id = int(data.split(":")[1])
            context.user_data["active_group_id"] = group_id
            return await self.send_action_panel(query.from_user.id, self.games[group_id], context)
        if data.startswith("act:"):
            return await self.handle_action(update, context)
        if data.startswith("vote:"):
            return await self.handle_vote(update, context)
        if data.startswith("lastwords:"):
            return await self.handle_lastwords_button(update, context)

    async def menu_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        key = query.data.split(":", 1)[1]
        if key == "shop":
            text = "🛍️ *Խանութ*\n\nԱպագայում այստեղ կարող ես գնել theme, title և special frames։ Հիմա խանութը safe-mode-ում է։"
        elif key == "rules":
            text = (
                "📜 *Կանոները*\n\n"
                "• Չմասնակցողը չի գրում\n"
                "• Մահացածը չի գրում\n"
                "• Գիշեր/քննարկում/քվեարկություն՝ 1 րոպե\n"
                "• Մեկ փուլում՝ մեկ քայլ\n"
                "• Սպամ չկա"
            )
        elif key == "roles":
            text = "🎭 *Դերերի մասին*\n\n" + "\n\n".join(ROLE_CARDS.values())
        elif key == "weekly":
            top = await self.db.weekly_top()
            if not top:
                text = "🏆 Այս շաբաթ դեռ առաջատար չկա։"
            else:
                rows = []
                for i, p in enumerate(top, 1):
                    tag = f"@{p['username']}" if p['username'] else p['full_name']
                    rows.append(f"{i}. {tag} — հաղթանակ {p['wins']} | rank {p['rank_name']}")
                text = "🏆 *Շաբաթվա լավագույն խաղացողներ*\n\n" + "\n".join(rows)
        elif key == "about":
            text = "ℹ️ *Խաղի մասին*\n\nFrom-ի մթնոլորտով Mafia ոճի խաղ։ Ստեղծող՝ bot pack generated for you."
        elif key == "profile":
            profile = await self.db.get_profile(query.from_user.id)
            text = (
                f"👤 *Պրոֆիլ*\n\nԽաղեր՝ {profile['games_played']}\nՀաղթանակներ՝ {profile['wins']}\n"
                f"Փող՝ {profile['money']}\nՓորձ՝ {profile['survival_points']}\nՌանկ՝ {profile['rank_name']}"
            )
        else:
            text = "Մենյուն հասանելի չէ։"
        await query.message.reply_text(text, parse_mode=ParseMode.MARKDOWN)

    async def handle_action(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        _, act, game_id_str, target_id_str = query.data.split(":")
        game = self.games.get(int(game_id_str))
        if not game:
            return
        actor = game.get(query.from_user.id)
        target = game.get(int(target_id_str))
        if not actor or not actor.alive or not target or not target.alive:
            await query.message.reply_text("Թիրախը կամ խաղացողը հասանելի չէ։")
            return
        if actor.used_action_night == game.round_no:
            await query.message.reply_text("Այս գիշեր արդեն քայլ արել ես։")
            return
        actor.used_action_night = game.round_no
        out = ""
        if act == "check":
            out = f"🔍 Դու ստուգեցիր {target.tag()} — նրա դերը *{target.role}* է։"
            await query.message.reply_text(out, parse_mode=ParseMode.MARKDOWN)
            if actor.role in {"Boyd", "Sara", "Kristi"}:
                await self.notify_visit(target.user_id, actor.role, context)
            await self.public_story(game, context, actor.role, f"{actor.role} գնաց մութ ճանապարհով և հետ եկավ նոր հուշումով։")
        elif act == "box":
            await query.message.reply_text(f"📦 Դու ուղարկեցիր {target.tag()}-ին դեպի տուփ...", parse_mode=ParseMode.MARKDOWN)
            await self.kill_player(game, target.user_id, context, killer_note=f"{target.tag()} անհետացավ տուփի մթության մեջ։")
            await self.public_story(game, context, actor.role, f"{actor.role} գնաց անտառ՝ գտնելու պատասխանները, բայց մի ստվեր բացվեց տուփի մոտ։")
        elif act == "sara":
            target.silenced_until_morning = True
            await query.message.reply_text(f"🕯️ Դու գնացիր {target.tag()}-ի մոտ։ Նա լուռ կմնա մինչև առավոտ։", parse_mode=ParseMode.MARKDOWN)
            await self.notify_visit(target.user_id, "Sara", context)
            await self.public_story(game, context, "Sara", f"Սառան անցավ պատուհանների կողքով և ինչ-որ մեկի ձայնը հանգավ մինչև առավոտ։")
        elif act == "heal":
            target.healed = True
            await query.message.reply_text(f"💉 Դու բուժեցիր {target.tag()}-ին։", parse_mode=ParseMode.MARKDOWN)
            await self.notify_visit(target.user_id, "Kristi", context)
            await self.public_story(game, context, "Kristi", f"Քրիստին վազեց օգնության, երբ քաղաքը նորից շունչը պահեց։")
        elif act == "protect":
            target.protected = True
            await query.message.reply_text(f"🛡️ Դու պաշտպանեցիր {target.tag()}-ին։", parse_mode=ParseMode.MARKDOWN)
            await self.public_story(game, context, "Donna", f"Դոննան փակեց դռները և ասաց՝ այս գիշեր բոլորը զգույշ լինեն։")
        elif act == "kill":
            game.actions.setdefault("monster_votes", {})[actor.user_id] = target.user_id
            leader_tag = game.get(game.monster_leader_id).tag() if game.monster_leader_id and game.get(game.monster_leader_id) else "—"
            await query.message.reply_text(f"👹 Քո ընտրությունը գրանցվեց։ Գլխավոր հրեշը՝ {leader_tag}")
            await self.broadcast_team_chat(game, "monsters", f"👹 {actor.tag()} ընտրեց {target.tag()}-ին որպես զոհ։", context)
            await self.public_story(game, context, "Monster", "Քաղաքի մյուս ծայրում լսվեց մի դանդաղ, սառը քայլերի ձայն...")
        await self.check_phase_fast_forward(game, context)

    async def notify_visit(self, target_user_id: int, visitor: str, context: ContextTypes.DEFAULT_TYPE):
        try:
            await context.bot.send_message(target_user_id, f"🚪 Այս գիշեր {visitor}-ը եկել է քո մոտ։")
        except Forbidden:
            pass

    async def public_story(self, game: GameState, context: ContextTypes.DEFAULT_TYPE, role: str, text: str):
        try:
            await context.bot.send_message(game.chat_id, f"✨ *Քայլ է արել {role}-ը*\n{text}", parse_mode=ParseMode.MARKDOWN)
        except Exception:
            pass

    async def night_timeout(self, context: CallbackContext):
        chat_id = context.job.data["chat_id"]
        game = self.games.get(chat_id)
        if not game or game.phase != Phase.NIGHT:
            return
        await self.resolve_night(game, context)

    async def resolve_night(self, game: GameState, context: ContextTypes.DEFAULT_TYPE):
        victim_id = None
        mvotes = game.actions.get("monster_votes", {})
        if mvotes:
            counts: Dict[int, int] = {}
            for tid in mvotes.values():
                counts[tid] = counts.get(tid, 0) + 1
            best = sorted(counts.items(), key=lambda x: (-x[1], x[0]))
            victim_id = best[0][0]
            if len(best) > 1 and best[0][1] == best[1][1] and game.monster_leader_id in mvotes:
                victim_id = mvotes[game.monster_leader_id]
        if victim_id:
            victim = game.get(victim_id)
            if victim and victim.healed:
                await context.bot.send_message(game.chat_id, f"💉 {victim.tag()} փրկվեց վերջին պահին։")
            else:
                await self.kill_player(game, victim_id, context)
        await self.start_discussion(game, context)

    async def start_discussion(self, game: GameState, context: ContextTypes.DEFAULT_TYPE):
        game.phase = Phase.DISCUSSION
        await self.restrict_for_phase(game, context)
        for p in game.players.values():
            if p.alive:
                p.silenced_until_morning = False
        msg = await context.bot.send_message(game.chat_id, f"☀️ *Քննարկում*\n1 րոպե ժամանակ ունեք խոսելու և կասկածելու համար։", parse_mode=ParseMode.MARKDOWN)
        game.discussion_message_id = msg.message_id
        await self.safe_pin(context, game.chat_id, msg.message_id)
        self.schedule_phase_job(context, game.chat_id, "discussion_timeout", phase_seconds(Phase.DISCUSSION), self.discussion_timeout)
        await self.check_win(game, context)

    async def discussion_timeout(self, context: CallbackContext):
        game = self.games.get(context.job.data["chat_id"])
        if not game or game.phase != Phase.DISCUSSION:
            return
        await self.start_voting(game, context)

    async def start_voting(self, game: GameState, context: ContextTypes.DEFAULT_TYPE):
        game.phase = Phase.VOTING
        game.votes.clear()
        await self.restrict_for_phase(game, context)
        msg = await context.bot.send_message(
            game.chat_id,
            "🗳️ *Քվեարկությունը սկսվել է*\nՍեղմիր կոճակը և քվեարկիր բոտի ներսում։",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🗳️ Գնալ քվեարկության", url=f"https://t.me/{context.bot.username}?start=g_{game.chat_id}")]])
        )
        game.vote_message_id = msg.message_id
        await self.safe_pin(context, game.chat_id, msg.message_id)
        for p in game.alive_players():
            try:
                await self.send_vote_panel(p.user_id, game, context)
            except Forbidden:
                pass
        self.schedule_phase_job(context, game.chat_id, "voting_timeout", phase_seconds(Phase.VOTING), self.voting_timeout)

    async def handle_vote(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        _, game_id_str, target_id_str = query.data.split(":")
        game = self.games.get(int(game_id_str))
        if not game or game.phase != Phase.VOTING:
            return
        voter = game.get(query.from_user.id)
        target = game.get(int(target_id_str))
        if not voter or not voter.alive or not target or not target.alive:
            await query.message.reply_text("Քվեարկությունը հասանելի չէ։")
            return
        if voter.silenced_until_morning:
            await query.message.reply_text("Դու չես կարող քվեարկել մինչև առավոտ։")
            return
        if voter.user_id in game.votes:
            await query.message.reply_text("Դու արդեն քվեարկել ես։")
            return
        game.votes[voter.user_id] = target.user_id
        await query.message.reply_text(f"✅ Դու քվեարկեցիր {target.tag()}-ի դեմ։")
        await context.bot.send_message(game.chat_id, f"🗳️ {voter.tag()} քվեարկեց {target.tag()}-ի դեմ։")
        await self.check_phase_fast_forward(game, context)

    async def voting_timeout(self, context: CallbackContext):
        game = self.games.get(context.job.data["chat_id"])
        if not game or game.phase != Phase.VOTING:
            return
        await self.resolve_voting(game, context)

    async def resolve_voting(self, game: GameState, context: ContextTypes.DEFAULT_TYPE):
        if not game.votes:
            await context.bot.send_message(game.chat_id, "🗳️ Ոչ ոք չքվեարկեց։ Քաղաքը լուռ մնաց։")
        else:
            counts: Dict[int, int] = {}
            for tid in game.votes.values():
                counts[tid] = counts.get(tid, 0) + 1
            sorted_votes = sorted(counts.items(), key=lambda x: (-x[1], x[0]))
            if len(sorted_votes) > 1 and sorted_votes[0][1] == sorted_votes[1][1]:
                await context.bot.send_message(game.chat_id, "⚖️ Ոչ-ոքի է։ Այսօր ոչ ոք դուրս չի գալիս։")
            else:
                eliminated_id = sorted_votes[0][0]
                await self.kill_player(game, eliminated_id, context, reveal=True)
        await self.check_win(game, context)
        if not game.game_over:
            game.round_no += 1
            await self.open_night(game, context)

    async def kill_player(self, game: GameState, user_id: int, context: ContextTypes.DEFAULT_TYPE, killer_note: Optional[str] = None, reveal: bool = True):
        player = game.get(user_id)
        if not player or not player.alive:
            return
        player.alive = False
        if user_id == game.monster_leader_id:
            monsters = [m.user_id for m in game.alive_monsters()]
            game.monster_leader_id = random.choice(monsters) if monsters else None
        line = f"💀 սպանվել է {player.tag()} նա {player.role}-ն էր" if reveal else f"💀 {player.tag()} մահացավ։"
        if killer_note:
            line += f"\n{killer_note}"
        await context.bot.send_message(game.chat_id, line)
        try:
            kb = [[InlineKeyboardButton("🕊️ Վերջին խոսք", callback_data=f"lastwords:{game.chat_id}")]]
            await context.bot.send_message(player.user_id, "Եթե ուզում ես, գրիր վերջին խոսքդ։", reply_markup=InlineKeyboardMarkup(kb))
        except Forbidden:
            pass

    async def handle_lastwords_button(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        group_id = int(query.data.split(":")[1])
        context.user_data["awaiting_last_words_for"] = group_id
        await query.message.reply_text("Գրիր քո վերջին խոսքը մեկ հաղորդագրությամբ։")

    async def text_router(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_chat.type == ChatType.PRIVATE:
            await self.handle_private_text(update, context)
        else:
            await self.handle_group_message(update, context)

    async def handle_private_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        await self.db.upsert_player(user)
        group_id = context.user_data.get("awaiting_last_words_for")
        if group_id and group_id in self.games:
            game = self.games[group_id]
            player = game.get(user.id)
            if player and not player.alive and not player.last_words_used:
                player.last_words_used = True
                context.user_data.pop("awaiting_last_words_for", None)
                await context.bot.send_message(game.chat_id, f"🕊️ Վերջին խոսք {player.tag()}-ից\n\n{update.effective_message.text}")
                await update.effective_message.reply_text("Վերջին խոսքը ուղարկվեց։")
                return
        text = update.effective_message.text or ""
        if text.startswith("#team "):
            group_id = context.user_data.get("active_group_id")
            game = self.games.get(group_id) if group_id else None
            if not game:
                await update.effective_message.reply_text("Ակտիվ թիմային չատ չկա։")
                return
            player = game.get(user.id)
            if not player or not player.alive:
                await update.effective_message.reply_text("Դու խաղացող չես։")
                return
            room = self.team_room_for_player(game, player)
            if not room:
                await update.effective_message.reply_text("Քո դերը հիմա թիմային չատ չունի։")
                return
            await self.broadcast_team_chat(game, room, f"💬 {player.tag()}: {text[6:]}", context)
            await update.effective_message.reply_text("Ուղարկվեց թիմային չատ։")
            return

    def team_room_for_player(self, game: GameState, player: GamePlayer) -> Optional[str]:
        if player.role == "Monster" and len(game.alive_monsters()) >= 2:
            return "monsters"
        if player.role in {"Boyd", "Tian"}:
            return "sheriffs"
        if player.role in {"Boyd", "Donna"}:
            return "leaders"
        return None

    async def broadcast_team_chat(self, game: GameState, room: str, text: str, context: ContextTypes.DEFAULT_TYPE):
        for p in game.alive_players():
            if room == "monsters" and p.role == "Monster":
                try:
                    await context.bot.send_message(p.user_id, text)
                except Forbidden:
                    pass
            elif room == "sheriffs" and p.role in {"Boyd", "Tian"}:
                try:
                    await context.bot.send_message(p.user_id, text)
                except Forbidden:
                    pass
            elif room == "leaders" and p.role in {"Boyd", "Donna"}:
                try:
                    await context.bot.send_message(p.user_id, text)
                except Forbidden:
                    pass

    async def handle_group_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat_id = update.effective_chat.id
        game = self.games.get(chat_id)
        if not game or game.phase == Phase.ENDED:
            return
        user_id = update.effective_user.id
        player = game.get(user_id)
        allowed = False
        if player and player.alive:
            if game.phase == Phase.DISCUSSION:
                allowed = True
            elif game.phase == Phase.VOTING:
                allowed = True
            elif game.phase == Phase.NIGHT:
                allowed = False
            if player.silenced_until_morning:
                allowed = False
        if not allowed:
            try:
                await update.effective_message.delete()
            except Exception:
                pass

    async def safe_pin(self, context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int):
        try:
            await context.bot.pin_chat_message(chat_id, message_id, disable_notification=True)
        except Exception as e:
            logger.warning("pin failed: %s", e)

    def schedule_phase_job(self, context: ContextTypes.DEFAULT_TYPE, chat_id: int, name: str, seconds: int, callback):
        for j in context.job_queue.get_jobs_by_name(f"{name}:{chat_id}"):
            j.schedule_removal()
        context.job_queue.run_once(callback, seconds, name=f"{name}:{chat_id}", data={"chat_id": chat_id})

    async def check_phase_fast_forward(self, game: GameState, context: ContextTypes.DEFAULT_TYPE):
        if game.phase == Phase.NIGHT:
            all_ready = True
            for p in game.alive_players():
                if p.role == "Resident":
                    continue
                if p.role == "Tian" and any(x.role == "Boyd" and x.alive for x in game.players.values()):
                    continue
                if p.role == "Monster":
                    if p.user_id not in game.actions.get("monster_votes", {}):
                        all_ready = False
                        break
                elif p.role in {"Boyd", "Donna", "Kristi", "Sara"}:
                    if p.used_action_night != game.round_no:
                        all_ready = False
                        break
            if all_ready:
                for j in context.job_queue.get_jobs_by_name(f"night_timeout:{game.chat_id}"):
                    j.schedule_removal()
                await self.resolve_night(game, context)
        elif game.phase == Phase.VOTING:
            active_voters = [p.user_id for p in game.alive_players() if not p.silenced_until_morning]
            if all(uid in game.votes for uid in active_voters):
                for j in context.job_queue.get_jobs_by_name(f"voting_timeout:{game.chat_id}"):
                    j.schedule_removal()
                await self.resolve_voting(game, context)

    async def check_win(self, game: GameState, context: ContextTypes.DEFAULT_TYPE):
        monsters = len(game.alive_monsters())
        town = len(game.town_alive())
        if monsters == 0:
            await self.finish_game(game, context, winner_team="town")
        elif monsters >= town:
            await self.finish_game(game, context, winner_team="monster")

    async def finish_game(self, game: GameState, context: ContextTypes.DEFAULT_TYPE, winner_team: str):
        if game.game_over:
            return
        game.game_over = True
        game.phase = Phase.ENDED
        await self.unlock_chat(game, context)
        winners = []
        rows = []
        for i, p in enumerate(game.players.values(), 1):
            won = (winner_team == "monster" and p.role == "Monster") or (winner_team == "town" and p.role != "Monster")
            await self.db.add_game_result(p.user_id, won, survived_rounds=game.round_no if p.alive else max(0, game.round_no - 1))
            if won:
                winners.append(p.tag())
            rows.append(f"{i}. {p.tag()} — {ROLES[p.role].emoji} {p.role}")
        text = (
            f"🏁 *Խաղը ավարտվեց*\n\n"
            f"Հաղթող թիմը՝ *{winner_team.upper()}*\n"
            f"Պարգև՝ հաղթողներին +1 փող\n\n"
            f"*Խաղացողներ և դերեր*\n" + "\n".join(rows) +
            f"\n\n*Հաղթողներ*\n" + "\n".join(winners)
        )
        await context.bot.send_message(game.chat_id, text, parse_mode=ParseMode.MARKDOWN)
        self.games.pop(game.chat_id, None)

    async def restrict_for_phase(self, game: GameState, context: ContextTypes.DEFAULT_TYPE):
        # Night: lock all. Discussion/Voting: unlock alive players only.
        for p in game.players.values():
            perms = ChatPermissions(
                can_send_messages=(game.phase in {Phase.DISCUSSION, Phase.VOTING} and p.alive and not p.silenced_until_morning),
                can_send_audios=False,
                can_send_documents=False,
                can_send_photos=False,
                can_send_videos=False,
                can_send_video_notes=False,
                can_send_voice_notes=False,
                can_send_polls=False,
                can_send_other_messages=False,
                can_add_web_page_previews=False,
                can_change_info=False,
                can_invite_users=False,
                can_pin_messages=False,
            )
            try:
                await context.bot.restrict_chat_member(game.chat_id, p.user_id, permissions=perms)
            except Exception:
                pass

    async def unlock_chat(self, game: GameState, context: ContextTypes.DEFAULT_TYPE):
        for p in game.players.values():
            perms = ChatPermissions(
                can_send_messages=True,
                can_send_audios=True,
                can_send_documents=True,
                can_send_photos=True,
                can_send_videos=True,
                can_send_video_notes=True,
                can_send_voice_notes=True,
                can_send_polls=True,
                can_send_other_messages=True,
                can_add_web_page_previews=True,
                can_change_info=False,
                can_invite_users=True,
                can_pin_messages=False,
            )
            try:
                await context.bot.restrict_chat_member(game.chat_id, p.user_id, permissions=perms)
            except Exception:
                pass


def build_application() -> Application:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is empty. Set it in .env")
    db = Database(DB_PATH)
    bot = FromMafiaBot(db)
    application = Application.builder().token(BOT_TOKEN).build()

    async def post_init(app: Application):
        await db.init()
        logger.info("DB ready")

    application.post_init = post_init
    application.add_handler(CommandHandler("start", bot.start_private))
    application.add_handler(CommandHandler("profile", bot.profile_cmd))
    application.add_handler(CommandHandler("roles", bot.roles_cmd))
    application.add_handler(CommandHandler("create_game", bot.create_game))
    application.add_handler(CommandHandler("start_game", bot.start_game))
    application.add_handler(CommandHandler("stop_game", bot.stop_game))
    application.add_handler(CommandHandler("action", bot.action_cmd))
    application.add_handler(CommandHandler("vote", bot.vote_cmd))
    application.add_handler(CallbackQueryHandler(bot.callback_router))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, bot.text_router))
    application.add_handler(CommandHandler("help", lambda u, c: u.effective_message.reply_text(GROUP_HELP, parse_mode=ParseMode.MARKDOWN)))
    return application


def main() -> None:
    app = build_application()
    logger.info("Bot started")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
