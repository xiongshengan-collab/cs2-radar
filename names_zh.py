import re
import unicodedata

WEAPONS = {
    'M4A1-S': 'M4A1 消音型', 'USP-S': 'USP 消音版', 'Glock-18': '格洛克 18 型',
    'Desert Eagle': '沙漠之鹰', 'Butterfly Knife': '蝴蝶刀', 'Karambit': '爪子刀',
    'Bayonet': '刺刀', 'M9 Bayonet': 'M9 刺刀', 'Sport Gloves': '运动手套',
}
SKINS = {
    'Case Hardened': '表面淬火', 'Redline': '红线', 'Asiimov': '二西莫夫',
    'Dragon Lore': '巨龙传说', 'Printstream': '印花集', 'Fade': '渐变之色',
    'Doppler': '多普勒', 'Gamma Doppler': '伽玛多普勒', 'Hyper Beast': '暴怒野兽',
    'The Empress': '皇后', 'Vulcan': '火神', 'Bloodsport': '血腥运动',
    'Neon Rider': '霓虹骑士', 'Wildfire': '野火', 'Neo-Noir': '黑色魅影',
    'The Emperor': '皇帝', 'Nightmare': '梦魇', 'Slate': '墨岩', 'Head Shot': '爆头',
    'Inheritance': '传承', 'Temukau': '反冲精英', 'Point Disarray': '混沌点阵',
}
WEARS = {
    'Factory New': '崭新出厂', 'Minimal Wear': '略有磨损', 'Field-Tested': '久经沙场',
    'Well-Worn': '破损不堪', 'Battle-Scarred': '战痕累累',
}
DEFAULT_ITEM = 'AK-47 | Case Hardened (Field-Tested)'
# Steam lists all five exteriors for the normal AK-47 | Point Disarray.
KNOWN_ITEMS = (DEFAULT_ITEM, *(f'AK-47 | Point Disarray ({wear})' for wear in WEARS))
HAN = re.compile(r'[\u3400-\u9fff]')
STATTRAK_PREFIX = 'stattrak'


def is_stattrak(name):
    return name.lstrip('★ ').casefold().startswith(STATTRAK_PREFIX)


def non_stattrak_sql(column):
    """Filter a canonical Steam name column in a static SQL query."""
    return f"LOWER(LTRIM({column}, '★ ')) NOT LIKE '{STATTRAK_PREFIX}%'"


def zh(name):
    weapon, separator, finish = name.partition(' | ')
    if not separator:
        return name
    prefix = ''
    for english, chinese in (
        ('★ StatTrak™ ', '★ 暗金 '), ('StatTrak™ ', '暗金 '),
        ('Souvenir ', '纪念品 '), ('★ ', '★ '),
    ):
        if weapon.startswith(english):
            prefix = chinese
            weapon = weapon[len(english):]
            break
    skin, _, wear = finish.rpartition(' (')
    wear = wear.removesuffix(')')
    # Other parenthesized values can be part of a sticker or agent name.
    if wear not in WEARS:
        skin, wear = finish, ''
    label = f'{prefix}{WEAPONS.get(weapon, weapon)}｜{SKINS.get(skin, skin)}'
    return f'{label}（{WEARS[wear]}）' if wear else label


def search_query(name):
    # Replace the common full-width punctuation without turning ™ into 'TM'.
    return name.strip().translate(str.maketrans('｜（）　−–—', '|() ---'))


def norm(name):
    name = search_query(name).replace('™', '')
    name = unicodedata.normalize('NFKC', name).casefold()
    name = re.sub(r'stattrak(?:\s*\(?暗金\)?)?', '暗金', name)
    name = re.sub(r'[（(](暗金|纪念品)[)）]', r'\1', name)
    name = re.sub(r'★|[\s|()]', '', name)
    return name


def extract(data):
    found = {}

    def visit(value):
        if isinstance(value, dict):
            name = value.get('marketHashName')
            if isinstance(name, str) and name.strip() and not HAN.search(name):
                label = next(
                    (value[field].strip()
                     for field in ('nameZh', 'chineseName', 'nameCN', 'nameCn', 'marketName', 'name')
                     if isinstance(value.get(field), str) and HAN.search(value[field])),
                    None,
                )
                if name not in found or label:
                    found[name] = label or zh(name)
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(data)
    return found


def search_candidates(name, search=None):
    name = search_query(name)
    term = norm(name)
    if not term:
        return {}
    local = {}
    for english in KNOWN_ITEMS:
        label = zh(english)
        aliases = (norm(english), norm(label))
        if term in aliases:
            return {english: label}
        if any(term in alias for alias in aliases):
            local[english] = label
    if search is None:
        return local

    found = search(name)
    if not found and name.count('|') == 1:
        finish = name.split('|', 1)[1].strip()
        skin, separator, wear = finish.rpartition('(')
        if separator and skin.strip() and wear.removesuffix(')').strip() in WEARS.values():
            found = search(skin.strip())
    return {**local, **found}


def resolve(name, search=None):
    name = search_query(name)
    if not name:
        raise ValueError('请输入完整饰品名称。')
    if not HAN.search(name):
        return name
    candidates = search_candidates(name, search)
    matches = [
        english for english, chinese in candidates.items()
        if norm(name) in (norm(chinese), norm(zh(english)))
    ]
    if len(matches) == 1:
        return matches[0]
    if candidates:
        raise ValueError('请在搜索结果中确认磨损、暗金或纪念品版本，再查询行情。')
    if search is None:
        raise ValueError('请通过 SteamDT 搜索确认这个中文饰品名称。')
    raise ValueError('SteamDT 未找到该名称，请尝试搜索饰品关键词。')
