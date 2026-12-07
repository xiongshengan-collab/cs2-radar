import re
WEAPONS={'AK-47':'AK-47','AWP':'AWP','M4A4':'M4A4','M4A1-S':'M4A1 消音型','USP-S':'USP 消音版','Glock-18':'格洛克 18 型','Desert Eagle':'沙漠之鹰','Butterfly Knife':'蝴蝶刀','Karambit':'爪子刀','Bayonet':'刺刀','M9 Bayonet':'M9 刺刀','Sport Gloves':'运动手套'}
SKINS={'Case Hardened':'表面淬火','Redline':'红线','Asiimov':'二西莫夫','Dragon Lore':'巨龙传说','Printstream':'印花集','Fade':'渐变之色','Doppler':'多普勒','Gamma Doppler':'伽玛多普勒','Hyper Beast':'暴怒野兽','The Empress':'皇后','Vulcan':'火神','Bloodsport':'血腥运动','Neon Rider':'霓虹骑士','Wildfire':'野火','Neo-Noir':'黑色魅影','The Emperor':'皇帝','Nightmare':'梦魇','Slate':'墨岩','Head Shot':'爆头','Inheritance':'传承','Temukau':'反冲精英'}
WEARS={'Factory New':'崭新出厂','Minimal Wear':'略有磨损','Field-Tested':'久经沙场','Well-Worn':'破损不堪','Battle-Scarred':'战痕累累'}
def zh(name):
    for en,cn in sorted({**WEAPONS,**SKINS,**WEARS,'StatTrak™':'StatTrak™（暗金）','Souvenir':'纪念品'}.items(),key=lambda x:-len(x[0])):
        name=name.replace(en,cn)
    return name.replace(' | ','｜')
def norm(s): return re.sub(r'[\s|｜()（）★™]','',s).lower()
def local_names():
    return [f'{w} | {s} ({a})' for w in WEAPONS for s in SKINS for a in WEARS]
def resolve(s):
    if not re.search('[\u4e00-\u9fff]',s): return s
    matches=[n for n in local_names() if norm(zh(n))==norm(s)]
    if len(matches)==1:return matches[0]
    raise ValueError('中文名称未匹配，请使用下方搜索选择官方名称，或输入完整英文名称。')
def extract(data):
    out={}
    def walk(x):
        if isinstance(x,dict):
            n=x.get('marketHashName'); c=next((x.get(k) for k in ('marketName','nameZh','chineseName','nameCN','name') if isinstance(x.get(k),str) and re.search('[\u4e00-\u9fff]',x[k])),None)
            if isinstance(n,str):out[n]=c or zh(n)
            for v in x.values():walk(v)
        elif isinstance(x,list):
            for v in x:walk(v)
    walk(data);return out
