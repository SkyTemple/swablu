import base64
import json
import logging
import mimetypes
import re
import traceback
import uuid
from abc import abstractmethod, ABC
from asyncio import Future
from http.client import HTTPConnection
from random import shuffle
from typing import Optional, Union

import tornado.web
import os
from requests_oauthlib import OAuth2Session
from oauthlib.oauth2.rfc6749.errors import InvalidGrantError, TokenExpiredError

from discord import Client, Guild, Member, HTTPException
from mysql.connector import MySQLConnection
from tornado import httputil

from swablu.config import discord_client, database, AUTHORIZATION_BASE_URL, OAUTH2_REDIRECT_URI, OAUTH2_CLIENT_ID, \
    OAUTH2_CLIENT_SECRET, TOKEN_URL, API_BASE_URL, DISCORD_GUILD_IDS, DISCORD_ADMIN_ROLES, get_rom_hacks, \
    regenerate_htaccess, DISCORD_CHANNEL_HACKS, update_hack, get_rom_hack, get_jam, add_jam_vote, \
    discord_writes_enabled, \
    get_jams, get_rom_hack_img, DISCORD_JAM_JURY_ROLE, get_hack_authors, update_hack_authors, get_jam_votes, \
    remove_jam_vote
from swablu.discord_util import regenerate_message, has_role, get_usernames, get_hack_author_names_str
from swablu.hack_type import get_hack_type_str
from swablu.specific.translate_webhook import TranslateHookHandler
from swablu.util import VotingAllowedStatus

OAUTH_SCOPE = ['identify']
DEFAULT_AUTHOR_DESCRIPTION = {
    'author': 'Capypara and SkyTemple contributors',
    'description': "ROM editor for Pokémon Mystery Dungeon Explorers of Sky. Lets you edit starters, graphics, scenes, dungeons and more!"
}
ALLOWED_MIMES = ['image/jpeg', 'image/png']

if 'http://' in OAUTH2_REDIRECT_URI:
    os.environ['OAUTHLIB_INSECURE_TRANSPORT'] = 'true'
logger = logging.getLogger(__name__)


def invalidate_cache(cache_tags):
    # noinspection PyTypeChecker
    try:
        c = HTTPConnection('varnish')
        c.putrequest('PURGE', '/', skip_host=True)
        c.putheader('xkey-purge', ' '.join(cache_tags))
        c.endheaders()
        c.send('')
        c.getresponse()
    except OSError as ex:
        logger.warning(f'Could not clear cache ({cache_tags}): {ex}')
    else:
        logger.info(f'Cleared cache ({cache_tags})')


def invalidate_jam_cache(jam_key: str, jam_data: str):
    tags_to_purge = [f'jam-{jam_key}']

    jam_data_json = json.loads(jam_data)
    for hack in jam_data_json["hacks"]:
        tags_to_purge.append(f'hack-{hack}')

    invalidate_cache(tags_to_purge)


class SessionTokenProvider:
    tokens = {}

    @classmethod
    def get(cls, session_id):
        if session_id in cls.tokens:
            return cls.tokens[session_id]
        return None

    @classmethod
    def set(cls, session_id, token):
        cls.tokens[session_id] = token


# noinspection PyAttributeOutsideInit,PyAbstractClass,PyShadowingNames
class BaseHandler(tornado.web.RequestHandler, ABC):
    def initialize(self, discord_client: Client, db: MySQLConnection):
        self.discord_client: Client = discord_client
        self.db: MySQLConnection = db
        self._allow_auth_without_hacks = False

    async def get(self, *args, **kwargs):
        try:
            if await self.auth(self._allow_auth_without_hacks):
                await self.do_get(*args, **kwargs)
        except Exception as err:
            self.set_status(500)
            logger.exception(err)
            await self.render("error.html", title="SkyTemple - Internal Server Error",
                              trace=traceback.format_exc(), err=err, **DEFAULT_AUTHOR_DESCRIPTION)

    @abstractmethod
    async def do_get(self, *args, **kwargs):
        pass

    async def auth(self, ignore_no_hacks=False):
        return True

    async def prepare(self):
        await self.discord_client.wait_until_ready()

    def token_updater(self, token):
        self.set_cookie('oauth2_token', token)

    def make_session(self, token=None, state=None, scope=None) -> OAuth2Session:
        return OAuth2Session(
            client_id=OAUTH2_CLIENT_ID,
            token=token,
            state=state,
            scope=scope,
            redirect_uri=OAUTH2_REDIRECT_URI,
            auto_refresh_kwargs={
                'client_id': OAUTH2_CLIENT_ID,
                'client_secret': OAUTH2_CLIENT_SECRET,
            },
            auto_refresh_url=TOKEN_URL,
            token_updater=self.token_updater
        )


class CacheableHandler(BaseHandler, ABC):
    def __init__(self, application: tornado.web.Application, request: httputil.HTTPServerRequest, **kwargs: any):
        self.cacheable = True
        self.cache_tags = []
        super().__init__(application, request, **kwargs)

    def set_status(self, status_code: int, reason: Optional[str] = None) -> None:
        if str(status_code)[0] != 2:
            self.cacheable = False
        super().set_status(status_code, reason)

    def finish(self, chunk: Optional[Union[str, bytes, dict]] = None) -> "Future[None]":
        if self._finished:
            raise RuntimeError("finish() called twice")
        if self.cacheable and len(self.cache_tags) > 0:
            self.set_header('Cache-Control', 'public, max-age=600, must-revalidate')
            for cache_tag in self.cache_tags:
                self.add_header('xkey', cache_tag)
        return super().finish(chunk)


# noinspection PyAbstractClass
class AuthenticatedHandler(BaseHandler, ABC):
    def __init__(self, application: tornado.web.Application, request: httputil.HTTPServerRequest, **kwargs: any):
        self.hack_access = []
        self.user_id = None
        self.is_admin = False
        super().__init__(application, request, **kwargs)

    async def auth(self, ignore_no_hacks=False):
        user_id = None
        auth_successful = False
        if self.get_secure_cookie('session_id'):
            sc = str(self.get_secure_cookie('session_id'), 'utf-8')
            discord = self.make_session(token=SessionTokenProvider.get(sc))
            try:
                user = discord.get(API_BASE_URL + '/users/@me').json()
                if 'id' in user:
                    user_id = user['id']
                    auth_successful = True
                else:
                    logger.warning(f"OAuth login error: {sc} - {user}")
            except InvalidGrantError:
                logger.warning(f"OAuth invalid grant error: {sc}")
            except TokenExpiredError:
                logger.warning(f"OAuth token expired error: {sc}")

        if not auth_successful:
            discord_session = self.make_session(scope=OAUTH_SCOPE)
            authorization_url, state = discord_session.authorization_url(AUTHORIZATION_BASE_URL)
            self.set_cookie('oauth2_state', state)
            self.set_secure_cookie('callback_url', self.request.uri)
            self.redirect(authorization_url, permanent=False)
            return False

        # Only first guild (SkyTemple) supported
        guild: Guild = discord_client.get_guild(DISCORD_GUILD_IDS[0])
        self.user_id = user_id
        member: Member = guild.get_member(int(user_id))
        if not member:
            # Try a direct fetch instead, in case the user isn't cached
            try:
                member = await guild.fetch_member(int(user_id))
            except HTTPException:
                pass

        if not member:
            if ignore_no_hacks:
                return True
            await self.not_authenticated()
            return False

        self.is_admin = any([r.id in DISCORD_ADMIN_ROLES for r in member.roles])
        if self.is_admin:
            self.hack_access = get_rom_hacks(self.db)
        else:
            self.hack_access = get_rom_hacks(self.db, filter_author_id=user_id)
        if len(self.hack_access) < 1:
            if ignore_no_hacks:
                return True
            await self.not_authenticated()
            return False
        return True

    async def not_authenticated(self):
        await self.render("not_authenticated.html", title="SkyTemple",
                          **DEFAULT_AUTHOR_DESCRIPTION)


# noinspection PyAbstractClass
class CallbackHandler(BaseHandler):
    async def do_get(self):
        logger.info("Trying OAuth...")
        if self.get_argument('error', default='') != '':
            self.set_status(400)
            return self.write(self.get_argument('error'))
        self.set_status(200)
        discord_session = self.make_session(state=self.get_cookie('oauth2_state'))
        token = discord_session.fetch_token(
            TOKEN_URL, self.get_argument('code'),
            client_secret=OAUTH2_CLIENT_SECRET,
            include_client_id=True
        )
        session_id = uuid.uuid4().hex
        self.set_secure_cookie('session_id', session_id)
        SessionTokenProvider.set(session_id, token)
        return self.redirect(self.get_secure_cookie('callback_url') if self.get_secure_cookie('callback_url') else '/edit')


# noinspection PyAbstractClass
class EditListHandler(AuthenticatedHandler):
    async def do_get(self, **kwargs):
        if len(self.hack_access) == 1:
            return self.redirect(f'/edit/{self.hack_access[0]["key"]}')
        await self.render('edit-list.html',
                          title='SkyTemple - Edit ROM Hack',
                          hack_list=sorted(self.hack_access, key=lambda h: h['key']),
                          **DEFAULT_AUTHOR_DESCRIPTION)


# noinspection PyAbstractClass
class ListHandler(CacheableHandler):
    async def do_get(self, **kwargs):
        jams = get_jams(self.db)
        hacks_pre = get_rom_hacks(self.db, sorted=True)
        hacks = []
        self.cache_tags.append(f'hack')
        for h in hacks_pre:
            if h['message_id'] is None:
                continue
            h['author'] = get_hack_author_names_str(database, h['key'])
            h['description'] = h['description'].splitlines()
            h['hack_type_printable'] = get_hack_type_str(h["hack_type"])
            h['featured_jams'] = []
            h['video'] = None  # don't show videos on the list.
            for jam in jams:
                if h['key'] in jam['hacks'].keys():
                    h['featured_jams'].append({
                        'key': jam['key'],
                        'name': jam['motto'],
                        'award': 'none' if 'awards' not in jam else self._get_award(h['key'], jam['awards'])
                    })
            hacks.append(h)
        await self.render('list.html',
                          title=f'SkyTemple Hack Directory',
                          hacks=hacks,
                          **DEFAULT_AUTHOR_DESCRIPTION)

    @staticmethod
    def _get_award(key, awards):
        if "diamond" in awards:
            for x in awards['diamond'].values():
                if key in x:
                    return 'diamond'
        if "golden" in awards:
            for x in awards['golden'].values():
                if key in x:
                    return 'golden'
        if "silver" in awards:
            for x in awards['silver'].values():
                if key in x:
                    return 'silver'
        if "bronze" in awards:
            for x in awards['bronze'].values():
                if key in x:
                    return 'bronze'
        return 'none'


# noinspection PyAbstractClass
class HackEntryHandler(CacheableHandler):
    async def do_get(self, **kwargs):
        hack = get_rom_hack(self.db, kwargs['hack_id'])
        if hack and hack['message_id']:
            self.cache_tags.append(f'hack-{hack["key"]}')
            authors = get_hack_author_names_str(database, hack['key'])
            desc = hack['description']
            description_lines = desc.splitlines()
            await self.render('hack_entry.html',
                              title=f'{hack["name"]} - SkyTemple Hack Directory',
                              hack=hack,
                              description=hack["description"],
                              hack_type=get_hack_type_str(hack["hack_type"]),
                              author=authors,
                              description_lines=description_lines)
            return
        return self.redirect('https://skytemple.org')


# noinspection PyAbstractClass
class HackImageHandler(CacheableHandler):
    async def do_get(self, **kwargs):
        hack_img = get_rom_hack_img(self.db, kwargs['hack_id'], kwargs['img_id'])
        if hack_img is not None:
            self.cache_tags.append(f'hack-{kwargs["hack_id"]}')
            prefix, data = hack_img.split(',')
            self.set_header('Content-Type', prefix.split(':')[1].split(';')[0])
            self.write(base64.b64decode(data))
            return
        self.write('404: Not Found')
        self.set_status(404, 'Not Found')


# noinspection PyAbstractClass
class JamHandler(CacheableHandler):
    async def do_get(self, **kwargs):
        jam = None
        try:
            jam = get_jam(self.db, kwargs['jam_key'])
        except Exception as ex:
            logger.warning("Jam error.", exc_info=ex)

        if jam is not None:
            self.cache_tags.append(f'jam-{kwargs["jam_key"]}')
            if 'voting_enabled' not in jam:
                jam['voting_enabled'] = False
            left = list(jam['hacks'].keys())
            winners = []
            all_awards = {}
            if 'awards' in jam:
                if 'diamond' in jam['awards']:
                    all_awards |= jam['awards']['diamond']
                if 'golden' in jam['awards']:
                    all_awards |= jam['awards']['golden']
                if 'silver' in jam['awards']:
                    all_awards |= jam['awards']['silver']
                if 'bronze' in jam['awards']:
                    all_awards |= jam['awards']['bronze']

                for award, hacks in all_awards.items():
                    for hack in hacks:
                        if hack in left:
                            winners.append(hack)
                            left.remove(hack)
            hackdata = {}
            for hack in jam['hacks'].keys():
                self.cache_tags.append(f'hack-{hack}')
                hackdata[hack] = get_rom_hack(self.db, hack)
                hackdata[hack]['author'] = get_hack_author_names_str(database, hack)
                hackdata[hack]['description'] = hackdata[hack]['description'].splitlines()
                hackdata[hack]['awards'] = []
                if 'awards' in jam:
                    for award, hacks in all_awards.items():
                        for ahack in hacks:
                            if ahack == hack:
                                hackdata[hack]['awards'].append(award)
            for dq in jam['dq']:
                member = discord_client.get_user(int(dq['author']))
                dq['author'] = "???" if member is None else member.name
            award_groups = {}
            if 'awards' in jam:
                if 'diamond' in jam['awards']:
                    for award in jam['awards']['diamond'].keys():
                        award_groups[award] = 'diamond'
                if 'golden' in jam['awards']:
                    for award in jam['awards']['golden'].keys():
                        award_groups[award] = 'golden'
                if 'silver' in jam['awards']:
                    for award in jam['awards']['silver'].keys():
                        award_groups[award] = 'silver'
                if 'bronze' in jam['awards']:
                    for award in jam['awards']['bronze'].keys():
                        award_groups[award] = 'bronze'
            shuffle(left)
            await self.render('jam.html',
                              jam_key=kwargs['jam_key'],
                              title=f'SkyTemple Hack Jam - {jam["motto"]}',
                              jam=jam,
                              cannot_vote=self.get_argument('cannot_vote', ''),
                              winners=winners,
                              others=left,
                              hackdata=hackdata, award_groups=award_groups,
                              description=jam['description'],
                              author="SkyTemple Community")
            return
        return self.redirect('https://skytemple.org')


# noinspection PyAbstractClass
class JamVoteHandler(AuthenticatedHandler):
    def __init__(self, application: tornado.web.Application, request: httputil.HTTPServerRequest, **kwargs: any):
        super().__init__(application, request, **kwargs)
        self._allow_auth_without_hacks = True

    async def do_get(self, **kwargs):
        jam = None
        try:
            jam = get_jam(self.db, kwargs['jam_key'])
        except Exception as ex:
            logger.warning("Jam vote error.", exc_info=ex)

        if jam is None:
            return self.redirect('https://skytemple.org')

        voting_allowed = await self._voting_allowed(jam, self.user_id)
        if voting_allowed == VotingAllowedStatus.ALLOWED:
            hacks = {}
            for hack_key in jam['hacks'].keys():
                hack = get_rom_hack(self.db, hack_key)
                hacks[hack_key] = hack["name"]

            votes = get_jam_votes(self.db, kwargs['jam_key'], self.user_id)
            if "gold" not in votes:
                votes["gold"] = ""
            if "silver" not in votes:
                votes["silver"] = ""
            if "bronze" not in votes:
                votes["bronze"] = ""

            await self.render('vote-form.html',
                              jam_key=kwargs['jam_key'],
                              title=f'SkyTemple Hack Jam - {jam["motto"]} - Voting',
                              jam=jam,
                              hacks=hacks,
                              votes=votes,
                              error_multiple_votes=bool(self.get_argument('error_multiple_votes', '')),
                              error_invalid_input=bool(self.get_argument('error_invalid_input', '')),
                              error_cannot_vote_own=bool(self.get_argument('error_cannot_vote_own', '')),
                              saved=bool(self.get_argument('saved', '')),
                              description=jam['description'],
                              author="SkyTemple Community")
            return
        elif voting_allowed == VotingAllowedStatus.NOT_ALLOWED_CLOSED:
            return self.redirect(f'/jam/{kwargs["jam_key"]}?cannot_vote=1')
        elif voting_allowed == VotingAllowedStatus.NOT_ALLOWED_JURY:
            return self.redirect(f'/jam/{kwargs["jam_key"]}?cannot_vote=2')
        else:
            # Fallback message
            return self.redirect(f'/jam/{kwargs["jam_key"]}?cannot_vote=3')

    async def post(self, jam_key):
        if not await self.auth():
            return

        jam = None
        try:
            jam = get_jam(self.db, jam_key)
        except Exception as ex:
            logger.warning("Jam vote error.", exc_info=ex)

        if jam is None:
            return self.redirect('https://skytemple.org')

        voting_allowed = await self._voting_allowed(jam, self.user_id)
        if voting_allowed == VotingAllowedStatus.ALLOWED:
            gold_vote = self.get_body_argument("gold", "")
            silver_vote = self.get_body_argument("silver", "")
            bronze_vote = self.get_body_argument("bronze", "")

            if gold_vote != "" and gold_vote not in jam['hacks'].keys():
                return self.redirect(f'/jam/{jam_key}/vote?error_invalid_input=1')
            if silver_vote != "" and silver_vote not in jam['hacks'].keys():
                return self.redirect(f'/jam/{jam_key}/vote?error_invalid_input=1')
            if bronze_vote != "" and bronze_vote not in jam['hacks'].keys():
                return self.redirect(f'/jam/{jam_key}/vote?error_invalid_input=1')

            hacks_voted_for = []
            if gold_vote != "":
                hacks_voted_for.append(gold_vote)
            if silver_vote != "":
                hacks_voted_for.append(silver_vote)
            if bronze_vote != "":
                hacks_voted_for.append(bronze_vote)

            if (len(hacks_voted_for) != len(set(hacks_voted_for))):
                return self.redirect(f'/jam/{jam_key}/vote?error_multiple_votes=1')

            author_hacks = set([h["key"] for h in get_rom_hacks(self.db, self.user_id)])
            if len(set(hacks_voted_for).intersection(author_hacks)) != 0:
                return self.redirect(f'/jam/{jam_key}/vote?error_cannot_vote_own=1')

            if gold_vote == "":
                remove_jam_vote(self.db, jam_key, self.user_id, 3)
            else:
                add_jam_vote(self.db, jam_key, self.user_id, gold_vote, 3)

            if silver_vote == "":
                remove_jam_vote(self.db, jam_key, self.user_id, 2)
            else:
                add_jam_vote(self.db, jam_key, self.user_id, silver_vote, 2)

            if bronze_vote == "":
                remove_jam_vote(self.db, jam_key, self.user_id, 1)
            else:
                add_jam_vote(self.db, jam_key, self.user_id, bronze_vote, 1)

            return self.redirect(f'/jam/{jam_key}/vote?saved=1')

        elif voting_allowed == VotingAllowedStatus.NOT_ALLOWED_CLOSED:
            return self.redirect(f'/jam/{jam_key}?cannot_vote=1')
        elif voting_allowed == VotingAllowedStatus.NOT_ALLOWED_JURY:
            return self.redirect(f'/jam/{jam_key}?cannot_vote=2')
        else:
            # Fallback message
            return self.redirect(f'/jam/{jam_key}?cannot_vote=3')

    async def _voting_allowed(self, jam, user_id) -> VotingAllowedStatus:
        if 'voting_enabled' not in jam:
            return VotingAllowedStatus.NOT_ALLOWED_CLOSED
        if not jam['voting_enabled']:
            return VotingAllowedStatus.NOT_ALLOWED_CLOSED
        # Jury members cannot vote
        if await has_role(self.discord_client, user_id, DISCORD_JAM_JURY_ROLE):
            return VotingAllowedStatus.NOT_ALLOWED_JURY
        return VotingAllowedStatus.ALLOWED


# noinspection PyAbstractClass
class EditFormHandler(AuthenticatedHandler):
    async def post(self, hack_id):
        key = self.get_body_argument('key', '')
        if not await self.auth():
            return
        hack = None
        for hackc in self.hack_access:
            if hackc['key'] == hack_id:
                hack = hackc
                break
        if key != hack_id or not hack:
            return self.redirect('/edit')

        editing = bool(hack['message_id'])

        hack['name'] = self.get_body_argument('name', '')
        hack['description'] = self.get_body_argument('description', '')
        hack['hack_type'] = self.get_body_argument('hack_type', '')
        if hack['name'] == '' or hack['description'] == '' or hack['hack_type'] == '':
            # Missing required arguments
            if self.is_admin:
                # At least update the author list
                self._try_update_hack_authors(hack_id, hack)
                return self.redirect(f'/edit/{hack_id}?saved_authors_only=1')

            return self.redirect(f'/edit/{hack_id}?missing_arg=1')
        logger.info("name: " + hack['name'])
        hack['url_main'] = self.get_body_argument('url_main', '')
        hack['url_discord'] = self.get_body_argument('url_discord', '')
        hack['url_download'] = self.get_body_argument('url_download', '')
        if "discord.com" in hack['url_download'] or "discordapp.com" in hack['url_download']:
            return self.redirect(f'/edit/{hack_id}?invalid_download_link=1')
        screenshot1 = self.request.files.get('screenshot1', None)
        screenshot2 = self.request.files.get('screenshot2', None)
        delete_screenshot_1 = self.get_body_argument('delscreenshot1', '') != ''
        delete_screenshot_2 = self.get_body_argument('delscreenshot2', '') != ''
        if delete_screenshot_1:
            hack['screenshot1'] = None
        elif screenshot1:
            mime = mimetypes.guess_type(screenshot1[0]['filename'])[0] or "application/octet-stream"
            if mime in ALLOWED_MIMES and len(screenshot1[0]["body"]) <= 1000000:
                hack['screenshot1'] = f'data:{mime};base64,{str(base64.b64encode(screenshot1[0]["body"]), "ascii")}'
        if delete_screenshot_2:
            hack['screenshot2'] = None
        elif screenshot2:
            mime = mimetypes.guess_type(screenshot2[0]['filename'])[0] or "application/octet-stream"
            if mime in ALLOWED_MIMES and len(screenshot2[0]["body"]) <= 1000000:
                hack['screenshot2'] = f'data:{mime};base64,{str(base64.b64encode(screenshot2[0]["body"]), "ascii")}'
        hack['video'] = self.get_body_argument('video', '')
        regex = re.compile(r'^.*((youtu.be\/)|(v\/)|(\/u\/\w\/)|(embed\/)|(watch\?))\??v?=?([^#&?]*).*')
        m = regex.match(hack['video'])
        if m:
            hack['video'] = m.group(7)

        if self.is_admin:
            self._try_update_hack_authors(hack_id, hack)

        if discord_writes_enabled():
            hack['message_id'] = await regenerate_message(database, self.discord_client, DISCORD_CHANNEL_HACKS,
                                                          int(hack['message_id']) if hack['message_id'] else None, hack)

        silent_edit = editing and self.get_body_argument('silent', '') != ''
        update_hack(self.db, hack, silent_edit)
        invalidate_cache(['hack', f'hack-{hack_id}'])
        regenerate_htaccess()
        return self.redirect(f'/edit/{hack_id}?saved=1')

    def _try_update_hack_authors(self, hack_id: str, hack: dict):
        authors = self.get_body_argument('authors', '').replace(" ", "")
        if authors == "":
            author_ids = []
        else:
            try:
                author_ids = [int(value) for value in authors.split(",")]
            except ValueError:
                return self.redirect(f'/edit/{hack_id}?invalid_author_list=1')

        if self.is_admin:
            update_hack_authors(self.db, hack['key'], author_ids)

    async def do_get(self, **kwargs):
        for hack in self.hack_access:
            if hack['key'] == kwargs['hack_id']:
                if self.is_admin:
                    author_ids = get_hack_authors(database, hack['key'])
                    author_names = get_usernames(author_ids)

                    author_ids_str = ",".join([str(_id) for _id in get_hack_authors(database, hack['key'])])
                    authors = [val for val in zip(author_ids, author_names)]
                else:
                    author_ids_str = ""
                    authors = []

                await self.render('edit-form.html',
                                  title='SkyTemple - Edit ROM Hack',
                                  hack=hack,
                                  saved=bool(self.get_argument('saved', '')),
                                  saved_authors_only=bool(self.get_argument('saved_authors_only', '')),
                                  missing_arg=bool(self.get_argument('missing_arg', '')),
                                  is_admin=bool(self.is_admin),
                                  author_ids=author_ids_str,
                                  authors=authors,
                                  invalid_download_link=bool(self.get_argument('invalid_download_link', '')),
                                  invalid_author_list=bool(self.get_argument('invalid_author_list', '')),
                                  **DEFAULT_AUTHOR_DESCRIPTION)
                return
        return self.redirect('/edit')


# noinspection PyAbstractClass
class EventListHandler(CacheableHandler):
    async def do_get(self, **kwargs):
        jams = get_jams(self.db)
        event_list = []

        for jam in jams:
            event_list.append({
                'key': jam['key'],
                'theme': jam['motto'],
            })

        await self.render('event-list.html',
                          title=f'SkyTemple Hack Directory',
                          event_list=event_list,
                          **DEFAULT_AUTHOR_DESCRIPTION)


extra = {
    "discord_client": discord_client,
    "db": database,
}

routes = [
    (r"/", ListHandler, extra),
    (r"/callback/?", CallbackHandler, extra),
    (r"/h/(?P<hack_id>[^\/]+)/?", HackEntryHandler, extra),
    (r"/himg/(?P<hack_id>[^\/]+)/(?P<img_id>\d).png", HackImageHandler, extra),
    (r"/jam/(?P<jam_key>[^\/]+)/?", JamHandler, extra),
    (r"/jam/(?P<jam_key>[^\/]+)/vote/?", JamVoteHandler, extra),
    (r"/edit/?", EditListHandler, extra),
    (r"/edit/(?P<hack_id>[^\/]+)/?", EditFormHandler, extra),
    (r"/translate_hook", TranslateHookHandler, extra),
    (r"/events", EventListHandler, extra),
]
