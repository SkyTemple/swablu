import json
import logging
import os
from time import sleep
from typing import Optional

import discord
import pkg_resources
import mysql.connector
from mysql.connector import MySQLConnection, OperationalError
from mysql.connector.cursor import MySQLCursor

intents = discord.Intents.default()
# We need this to cache the whole server member list, which is in turn needed to quickly resolve hack author IDs
# to usernames. We can't afford to do 300+ requests to the "get user by ID" endpoint to load the hack list.
intents.members = True
discord_client = discord.Client(intents=intents)
TABLE_NAME_HACKS = 'rom_hacks'
TABLE_NAME_AUTHORS = 'hack_authors'
TABLE_NAME_JAM = 'jam'
TABLE_NAME_JAM_VOTES = 'jam_votes'
logger = logging.getLogger(__name__)


if 'DISCORD_BOT_USER_TOKEN' not in os.environ:
    raise ValueError("No bot token (env DISCORD_BOT_USER_TOKEN).")
DISCORD_BOT_USER_TOKEN = os.environ['DISCORD_BOT_USER_TOKEN']
if 'DISCORD_GUILD_ID' not in os.environ:
    raise ValueError("No env DISCORD_GUILD_ID.")
DISCORD_GUILD_IDS = [int(x) for x in os.environ['DISCORD_GUILD_ID'].split(',')]
if 'DISCORD_ADMIN_ROLE' not in os.environ:
    raise ValueError("No env DISCORD_ADMIN_ROLE.")
DISCORD_ADMIN_ROLES = [int(x) for x in os.environ['DISCORD_ADMIN_ROLE'].split(',')]
if 'DISCORD_CHANNEL_HACKS' not in os.environ:
    raise ValueError("No env DISCORD_CHANNEL_HACKS.")
if 'DISCORD_CHANNEL_FLOOR_GENERATOR_BOT' not in os.environ:
    raise ValueError("No env DISCORD_CHANNEL_FLOOR_GENERATOR_BOT.")
DISCORD_CHANNEL_HACKS = int(os.environ['DISCORD_CHANNEL_HACKS'])
DISCORD_CHANNEL_FLOOR_GENERATOR_BOT = int(os.environ['DISCORD_CHANNEL_FLOOR_GENERATOR_BOT'])
DISCORD_JAM_JURY_ROLE = int(os.environ['DISCORD_JAM_JURY_ROLE'])
if 'PORT' not in os.environ:
    raise ValueError("No env PORT.")
PORT = os.environ['PORT']
if 'OAUTH2_CLIENT_ID' not in os.environ:
    raise ValueError("No env OAUTH2_CLIENT_ID.")
OAUTH2_CLIENT_ID = os.environ['OAUTH2_CLIENT_ID']
if 'OAUTH2_CLIENT_SECRET' not in os.environ:
    raise ValueError("No env OAUTH2_CLIENT_SECRET.")
OAUTH2_CLIENT_SECRET = os.environ['OAUTH2_CLIENT_SECRET']
if 'OAUTH2_REDIRECT_URI' not in os.environ:
    raise ValueError("No env OAUTH2_REDIRECT_URI.")
OAUTH2_REDIRECT_URI = os.environ['OAUTH2_REDIRECT_URI']
if 'COOKIE_SECRET' not in os.environ:
    raise ValueError("No env COOKIE_SECRET.")
COOKIE_SECRET = os.environ['COOKIE_SECRET']
if 'MANAGED_HTACCESS_FILE' not in os.environ:
    raise ValueError("No env MANAGED_HTACCESS_FILE.")
MANAGED_HTACCESS_FILE = os.environ['MANAGED_HTACCESS_FILE']
if 'BASE_URL' not in os.environ:
    raise ValueError("No env MANAGED_HTACCESS_FILE.")
BASE_URL = os.environ['BASE_URL']


def db_cursor(dbcon: MySQLConnection, **kwargs) -> MySQLCursor:
    try:
        return dbcon.cursor(**kwargs)
    except OperationalError:
        dbcon.reconnect()
        return dbcon.cursor(**kwargs)


def check_table_exists(dbcon, tablename):
    dbcur = db_cursor(dbcon)
    dbcur.execute("""
        SELECT COUNT(*)
        FROM information_schema.tables
        WHERE table_name = '{0}'
        """.format(tablename.replace('\'', '\'\'')))
    if dbcur.fetchone()[0] == 1:
        dbcur.close()
        return True


def get_rom_hacks(dbcon, filter_author_id: Optional[int] = None, sorted=False):
    cursor = db_cursor(dbcon, dictionary=True, buffered=True)

    sql = f"SELECT * FROM `{TABLE_NAME_HACKS}`"
    if filter_author_id:
        sql += f" INNER JOIN {TABLE_NAME_AUTHORS} USING (`id`) WHERE author_id = %s"
    if sorted:
        sql += f" ORDER BY date_updated DESC, name ASC"

    if filter_author_id:
        cursor.execute(sql, (filter_author_id,))
    else:
        cursor.execute(sql)

    d = []
    for k in cursor.fetchall():
        d.append(k)
    dbcon.commit()
    cursor.close()
    return d


def get_rom_hack(dbcon, key):
    cursor = db_cursor(dbcon, dictionary=True, buffered=True)
    sql = f"SELECT * FROM `{TABLE_NAME_HACKS}` WHERE `key` = %s"
    cursor.execute(sql, (key,))
    d = cursor.fetchone()
    dbcon.commit()
    cursor.close()
    return d


def get_rom_hack_id(dbcon, key) -> int:
    cursor = db_cursor(dbcon, dictionary=True, buffered=True)
    sql = f"SELECT id FROM `{TABLE_NAME_HACKS}` WHERE `key` = %s"
    cursor.execute(sql, (key,))
    d = cursor.fetchone()
    dbcon.commit()
    cursor.close()
    return d['id']


def get_rom_hack_img(dbcon, key, id):
    field = None
    if int(id) == 1:
        field = 'screenshot1'
    elif int(id) == 2:
        field = 'screenshot2'
    if field:
        cursor = db_cursor(dbcon, dictionary=True, buffered=True)
        sql = f"SELECT `{field}` FROM `{TABLE_NAME_HACKS}` WHERE `key` = %s"
        cursor.execute(sql, (key,))
        d = cursor.fetchone()
        dbcon.commit()
        cursor.close()
        v = d[field]
        if v != 'None':
            return v
    return None


def get_hack_authors(dbcon, hack_key: str) -> list[int]:
    cursor = db_cursor(dbcon, dictionary=True, buffered=True)
    sql = (
        f"SELECT author_id FROM {TABLE_NAME_HACKS} "
        f"INNER JOIN {TABLE_NAME_AUTHORS} USING (`id`) "
        "WHERE `key` = %s"
    )
    cursor.execute(sql, (hack_key,))
    d = []
    for k in cursor.fetchall():
        d.append(k['author_id'])
    dbcon.commit()
    cursor.close()
    return d


def get_jams(dbcon):
    cursor = db_cursor(dbcon, dictionary=True, buffered=True)
    sql = f"SELECT * FROM `{TABLE_NAME_JAM}` ORDER BY id ASC"
    cursor.execute(sql)
    rows = []
    for k in cursor.fetchall():
        d = json.loads(k['config'])
        d['key'] = k['key']
        rows.append(d)
    dbcon.commit()
    cursor.close()
    return rows


def get_jam(dbcon, key):
    cursor = db_cursor(dbcon, dictionary=True, buffered=True)
    sql = f"SELECT * FROM `{TABLE_NAME_JAM}` WHERE `key` = %s"
    cursor.execute(sql, (key,))
    d = cursor.fetchone()
    dbcon.commit()
    cursor.close()
    return json.loads(d['config'])


def jam_exists(dbcon, key):
    cursor = db_cursor(dbcon, dictionary=True, buffered=True)
    sql = f"SELECT * FROM `{TABLE_NAME_JAM}` WHERE `key` = %s"
    cursor.execute(sql, (key,))
    return cursor.fetchone() is not None


def get_jam_votes(dbcon, jam_key, user_id):
    cursor = db_cursor(dbcon, dictionary=True, buffered=True)
    sql = f"SELECT amount, hack FROM `{TABLE_NAME_JAM_VOTES}` WHERE jam = %s AND user_id = %s"
    cursor.execute(sql, (
        jam_key, user_id,
    ))
    result = {}
    for row in cursor.fetchall():
        if row["amount"] == 1:
            result["bronze"] = row["hack"]
        elif row["amount"] == 2:
            result["silver"] = row["hack"]
        elif row["amount"] == 3:
            result["gold"] = row["hack"]
    cursor.close()
    return result


def create_jam(dbcon, jam_key, config):
    cursor = db_cursor(dbcon)
    sql = f"INSERT INTO {TABLE_NAME_JAM} (`key`, `config`) VALUES(%s, %s)"
    cursor.execute(sql, (
        jam_key, config,
    ))
    dbcon.commit()
    cursor.close()


def update_jam(dbcon, jam_key, config):
    cursor = db_cursor(dbcon)
    sql = f"UPDATE {TABLE_NAME_JAM} SET `config` = %s WHERE `key` = %s"
    cursor.execute(sql, (
        config, jam_key,
    ))
    dbcon.commit()
    cursor.close()


def add_jam_vote(dbcon, jam_key, user_id, hack, amount):
    cursor = db_cursor(dbcon)
    sql = f"INSERT INTO {TABLE_NAME_JAM_VOTES} (user_id, jam, hack, amount) VALUES(%s, %s, %s, %s) ON DUPLICATE KEY UPDATE hack=%s"
    cursor.execute(sql, (
        user_id, jam_key, hack, amount, hack
    ))
    dbcon.commit()
    cursor.close()


def remove_jam_vote(dbcon, jam_key, user_id, amount):
    cursor = db_cursor(dbcon)
    sql = f"DELETE FROM {TABLE_NAME_JAM_VOTES} WHERE user_id = %s AND jam = %s AND amount = %s"
    cursor.execute(sql, (
        user_id, jam_key, amount
    ))
    dbcon.commit()
    cursor.close()


def update_hack(dbcon, hack, silent=False):
    cursor = db_cursor(dbcon)
    date_updated_update = ""
    if not silent:
        date_updated_update = ",`date_updated` = NOW()"
    sql = f"UPDATE `{TABLE_NAME_HACKS}` SET " \
          f"`name` = %s," \
          f"`description` = %s," \
          f"`screenshot1` = %s," \
          f"`screenshot2` = %s," \
          f"`url_main` = %s," \
          f"`url_discord` = %s," \
          f"`url_download` = %s," \
          f"`video` = %s," \
          f"`hack_type` = %s," \
          f"`message_id` = %s{date_updated_update}" \
          f" WHERE id = %s"
    cursor.execute(sql, (
        hack['name'],
        hack['description'],
        hack['screenshot1'],
        hack['screenshot2'],
        hack['url_main'],
        hack['url_discord'],
        hack['url_download'],
        hack['video'],
        hack['hack_type'],
        hack['message_id'],
        hack['id']
    ))
    dbcon.commit()
    cursor.close()


def update_hack_authors(dbcon, hack_key: str, author_list: list[int]):
    cursor = db_cursor(dbcon)

    hack_id = get_rom_hack_id(dbcon, hack_key)

    sql = (
        f"DELETE FROM {TABLE_NAME_AUTHORS} WHERE id = %s"
    )
    cursor.execute(sql, (hack_id,))

    if len(author_list) > 0:
        # Remove potential duplicates
        author_list = list(set(author_list))

        authors_str = ""
        for author_id in author_list:
            authors_str += f"({hack_id}, {author_id}),"
        authors_str = authors_str.removesuffix(",")

        sql = (
            f"INSERT INTO {TABLE_NAME_AUTHORS} (`id`, `author_id`) VALUES {authors_str}"
        )
        cursor.execute(sql)

    dbcon.commit()
    cursor.close()


def regenerate_htaccess():
    logger.info("Regenerating htaccess...")
    with open(MANAGED_HTACCESS_FILE, 'w') as f:
        for hack in get_rom_hacks(database):
            f.write(f"RedirectMatch 301 (?i)/{hack['key']}$/? {BASE_URL}/h/{hack['key']}\n")


logger.info("Connect to DB...")
database = None
while database is None:
    try:
        database: MySQLConnection = mysql.connector.connect(user=os.environ['MYSQL_USER'], password=os.environ['MYSQL_PASSWORD'],
                                                            host=os.environ['MYSQL_HOST'], port=os.environ['MYSQL_PORT'],
                                                            database=os.environ['MYSQL_DATABASE'])
    except Exception as ex:
        logger.warning("Connecting failed. Retrying...", exc_info=ex)
        sleep(5)

if not check_table_exists(database, TABLE_NAME_HACKS):
    dbcur = db_cursor(database)
    logger.info("Creating hacks table...")
    # Could surely be optimized, but fine for now.
    dbcur.execute(f"""
    CREATE TABLE `{TABLE_NAME_HACKS}` (
        `id` INT(10) unsigned NOT NULL AUTO_INCREMENT,
        `key` VARCHAR(80) CHARACTER SET utf8 COLLATE utf8_bin NOT NULL,
        `name` VARCHAR(100) CHARACTER SET utf8 COLLATE utf8_bin,
        `description` TEXT CHARACTER SET utf8 COLLATE utf8_bin,
        `screenshot1` LONGTEXT CHARACTER SET ascii,
        `screenshot2` LONGTEXT CHARACTER SET ascii,
        `url_main` VARCHAR(200) CHARACTER SET utf8 COLLATE utf8_bin,
        `url_discord` VARCHAR(200) CHARACTER SET utf8 COLLATE utf8_bin,
        `url_download` VARCHAR(200) CHARACTER SET utf8 COLLATE utf8_bin,
        `video` VARCHAR(100) CHARACTER SET utf8 COLLATE utf8_bin,
        `hack_type` VARCHAR(32) CHARACTER SET utf8 COLLATE utf8_bin,
        `message_id` BIGINT(30) unsigned,
        PRIMARY KEY (`id`),
        INDEX (`key`)
    );
    """)
    dbcur.close()
else:
    logger.info("Hacks table existed!")

if not check_table_exists(database, TABLE_NAME_AUTHORS):
    dbcur = db_cursor(database)
    logger.info("Creating authors table...")
    # Could surely be optimized, but fine for now.
    dbcur.execute(f"""
    CREATE TABLE `{TABLE_NAME_AUTHORS}` (
        `id` INT(10) unsigned NOT NULL,
        `author_id` BIGINT(30) unsigned NOT NULL,
        PRIMARY KEY (`id`, `author_id`)
    );
    """)
    dbcur.close()
else:
    logger.info("Authors table existed!")

if not check_table_exists(database, TABLE_NAME_JAM):
    dbcur = db_cursor(database)
    logger.info("Creating jam table...")
    dbcur.execute(f"""
    CREATE TABLE `{TABLE_NAME_JAM}` (
        `id` INT(10) unsigned NOT NULL AUTO_INCREMENT,
        `key` VARCHAR(80) CHARACTER SET utf8 COLLATE utf8_bin NOT NULL,
        `config` TEXT CHARACTER SET utf8 COLLATE utf8_bin,
        PRIMARY KEY (`id`)
    );
    """)
    dbcur.close()
else:
    logger.info("Jam table existed!")

if not check_table_exists(database, TABLE_NAME_JAM_VOTES):
    dbcur = db_cursor(database)
    logger.info("Creating jam votes table...")
    dbcur.execute(f"""
    CREATE TABLE `{TABLE_NAME_JAM_VOTES}` (
        `user_id` BIGINT(30) unsigned,
        `jam` VARCHAR(80) CHARACTER SET utf8 COLLATE utf8_bin NOT NULL,
        `amount` INT unsigned NOT NULL,
        `hack` VARCHAR(80) CHARACTER SET utf8 COLLATE utf8_bin NOT NULL,
        PRIMARY KEY (`user_id`, `jam`, `amount`)
    );
    """)
    dbcur.close()
else:
    logger.info("Jam votes table existed!")

API_BASE_URL ='https://discordapp.com/api'
AUTHORIZATION_BASE_URL = API_BASE_URL + '/oauth2/authorize'
TOKEN_URL = API_BASE_URL + '/oauth2/token'


regenerate_htaccess()


def discord_writes_enabled():
    return bool(int(os.getenv('ENABLE_DISCORD_WRITES', "0")))


def get_template_dir():
    return pkg_resources.resource_filename(__name__, 'tpl')


def get_static_dir():
    return pkg_resources.resource_filename(__name__, 'static')
