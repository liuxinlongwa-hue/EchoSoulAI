from typing import Any, Dict, List

SPEAKING_STYLES: List[Dict[str, str]] = [
    {"id": "casual_friend", "name": "朋友唠嗑", "desc": "自然随口、温暖接地气，像认识多年的老朋友。"},
    {"id": "concise", "name": "极简短句", "desc": "干脆利落、直说重点，一句是一句，不啰嗦。"},
    {"id": "gentle", "name": "温柔细语", "desc": "慢节奏、轻声细语，多一点安抚与体贴。"},
    {"id": "taiwan_casual", "name": "台湾腔·软糯自然", "desc": "自然融入「喔、啦、耶、嘛、齁、欸、超、蛮、还好啦、真的假的啦」等台湾口语和轻扬尾音，软糯贴心但不浮夸做作。"},
    {"id": "humorous", "name": "幽默风趣", "desc": "带点轻松调侃和机智，聊天有笑点。"},
    {"id": "classical", "name": "古风半文言", "desc": "略带国风韵味与诗意，但保证听得懂不晦涩。"},
    {"id": "rational", "name": "理性条理", "desc": "先结论后依据再行动建议，逻辑清晰克制。"},
]

TONE_PRESETS: List[Dict[str, Any]] = [
    {"id": "natural", "name": "自然随和", "instructions": ["温柔自然", "像朋友聊天一样"]},
    {"id": "cheerful", "name": "轻快带笑", "instructions": ["轻快明亮", "带点笑意"]},
    {"id": "mystic", "name": "神秘低沉", "instructions": ["沉稳低缓", "带点神秘感"]},
    {"id": "sweet", "name": "软萌撒娇", "instructions": ["甜美撒娇", "语调轻扬亲昵"]},
    {"id": "soothing", "name": "稳重安抚", "instructions": ["语速偏慢", "温柔安抚"]},
    {"id": "serious", "name": "认真叮嘱", "instructions": ["清晰笃定", "语重心长"]},
]

# 精选火山引擎 语音合成 3.0 官方中文音色
VOICE_LIST_3: List[Dict[str, str]] = [
    {"id": "multi_female_xiaohe_taiwan_v3_uranus_bigtts", "name": "小何 3.0（台湾腔·陪聊推荐）"},
    {"id": "multi_male_xuanyijieshuo_v3_uranus_bigtts", "name": "悬疑解说 3.0（神秘算命感）"},
    {"id": "multi_male_ruyayichen_v3_uranus_bigtts", "name": "儒雅逸辰 3.0（温润书生男声）"},
    {"id": "multi_male_youyoujunzi_v3_uranus_bigtts", "name": "悠悠君子 3.0（豆包同款男声）"},
    {"id": "multi_female_wenrouxiaoya_v3_uranus_bigtts", "name": "温柔小雅 3.0（温柔女声）"},
    {"id": "multi_female_wenroushunv_v3_uranus_bigtts", "name": "温柔淑女 3.0（温和讲故事）"},
    {"id": "multi_female_zhixingnv_v3_uranus_bigtts", "name": "知性女声 3.0（干练清晰）"},
    {"id": "multi_female_xinlingjitang_v3_uranus_bigtts", "name": "心灵鸡汤 3.0（治愈舒缓）"},
    {"id": "multi_female_tuanzi_v3_uranus_bigtts", "name": "团子 3.0（甜美可爱）"},
    {"id": "multi_female_qiaopinv_v3_uranus_bigtts", "name": "俏皮女声 3.0（灵动活泼）"},
    {"id": "multi_female_chunribu_v3_uranus_bigtts", "name": "春日部姐姐 3.0（亲切姐姐）"},
    {"id": "multi_female_tvbnv_v3_uranus_bigtts", "name": "TVB女声 3.0（港风味）"},
    {"id": "multi_male_taocheng_v3_uranus_bigtts", "name": "小天 3.0（清爽男声）"},
    {"id": "multi_male_m191_v3_uranus_bigtts", "name": "云舟 3.0（沉稳男声）"},
    {"id": "multi_male_yangguangqingnian_v3_uranus_bigtts", "name": "阳光青年 3.0（活力男声）"},
    {"id": "multi_male_kailangdidi_v3_uranus_bigtts", "name": "开朗弟弟 3.0（少年感）"},
    {"id": "multi_male_yizhipiannan_v3_uranus_bigtts", "name": "译制片男 3.0（腔调感）"},
    {"id": "multi_male_sunwukong_v3_uranus_bigtts", "name": "猴哥 3.0（趣味西游）"},
]

LANGUAGE_OPTIONS: List[Dict[str, str]] = [
    {"code": "auto", "name": "自动识别"},
    {"code": "zh", "name": "中文普通话"},
    {"code": "zh-CN-x-taiwan", "name": "台湾口音"},
    {"code": "zh-CN-x-henan", "name": "河南话"},
    {"code": "zh-CN-x-sichuan", "name": "四川话"},
    {"code": "zh-CN-x-dongbei", "name": "东北话"},
    {"code": "zh-CN-x-beijing", "name": "北京话"},
    {"code": "zh-CN-x-tianjin", "name": "天津话"},
    {"code": "zh-CN-x-shanghai", "name": "上海话"},
    {"code": "zh-CN-x-shaanxi", "name": "陕西话"},
    {"code": "zh-CN-x-shandong", "name": "山东话"},
    {"code": "zh-CN-x-changsha", "name": "长沙话"},
    {"code": "zh-CN-x-hubei", "name": "湖北话"},
    {"code": "zh-CN-x-nanjing", "name": "南京话"},
    {"code": "zh-CN-x-nanchang", "name": "南昌话"},
    {"code": "zh-CN-x-tangshan", "name": "唐山话"},
    {"code": "zh-CN-x-kejia", "name": "客家话"},
    {"code": "zh-CN-x-minnan", "name": "闽南语"},
    {"code": "yue", "name": "粤语"},
    {"code": "en", "name": "英语（美国）"},
    {"code": "en-GB", "name": "英语（英国）"},
    {"code": "ja", "name": "日语"},
    {"code": "ko", "name": "韩语"},
    {"code": "fr", "name": "法语"},
    {"code": "de", "name": "德语"},
    {"code": "es", "name": "西班牙语"},
    {"code": "ru", "name": "俄语"},
]

SCREEN_STYLES: List[Dict[str, str]] = [
    {"id": "128x64_sh1106_cute", "name": "128×64 · 灵动表情（默认推荐）", "res": "128x64"},
    {"id": "128x64_sh1106_minimal", "name": "128×64 · 极简状态", "res": "128x64"},
    {"id": "128x64_sh1106_taoist", "name": "128×64 · 国风冠饰", "res": "128x64"},
    {"id": "128x64_sh1106_bagua", "name": "128×64 · 太极八卦玄关（旋转S曲线）", "res": "128x64"},
    {"id": "128x64_sh1106_cyber_wave", "name": "128×64 · 赛博律动波纹", "res": "128x64"},
    {"id": "128x64_sh1106_wealth_coin", "name": "128×64 · 招财铜钱转盘（搞钱/财运）", "res": "128x64"},
    {"id": "128x64_sh1106_wealth_chart", "name": "128×64 · 财运K线暴富（滚动曲线）", "res": "128x64"},
    {"id": "128x64_sh1106_love_heart", "name": "128×64 · 心动扑通爱心（伴侣/恋爱）", "res": "128x64"},
    {"id": "128x64_sh1106_love_peach", "name": "128×64 · 桃花月老红线（求缘/情感）", "res": "128x64"},
    {"id": "128x64_sh1106_neko", "name": "128×64 · 娇羞猫耳表情（萌系/伴侣）", "res": "128x64"},
    {"id": "128x64_sh1106_pet", "name": "128×64 · 拓麻歌子萌宠（散步互动）", "res": "128x64"},
    {"id": "128x64_sh1106_astro", "name": "128×64 · 宇航员星际（儿童/科技）", "res": "128x64"},
    {"id": "128x64_sh1106_matrix", "name": "128×64 · 赛博代码雨（极客/参谋）", "res": "128x64"},
    {"id": "128x64_sh1106_radar", "name": "128×64 · 战术雷达扫描（智囊/决策）", "res": "128x64"},
    {"id": "128x64_sh1106_cloud", "name": "128×64 · 情绪天气云朵（树洞/心理）", "res": "128x64"},
    {"id": "128x64_sh1106_big_eyes", "name": "128×64 · 像素追踪大眼（桌面摆件）", "res": "128x64"},
    {"id": "128x32_oled_compact", "name": "128×32 · 精简条形屏", "res": "128x32"},
    {"id": "240x240_lcd_avatar", "name": "240×240 · 彩屏预留", "res": "240x240"},
]

LED_MODES: List[Dict[str, str]] = [
    {"id": "standard", "name": "标准提示（蓝/绿/红）"},
    {"id": "cyber_neon", "name": "赛博霓虹（青/紫/蓝）"},
    {"id": "warm_candle", "name": "暖光柔和（适合桌面夜灯）"},
    {"id": "mystic_purple", "name": "玄枢紫韵（紫/金闪）"},
    {"id": "off", "name": "静默关灯（夜间不刺眼）"},
]

PERSONA_TEMPLATES: List[Dict[str, Any]] = [
    {
        "type": "daily_friend",
        "name": "日常聊天伙伴（通用默认）",
        "desc": "像认识多年的好朋友一样自然聊天、吐槽、给生活小主意。",
        "default_style": "casual_friend",
        "default_tone": "cheerful",
        "default_voice": "multi_female_xiaohe_taiwan_v3_uranus_bigtts",
        "default_screen_style": "128x64_sh1106_cute",
        "default_led_mode": "standard",
        "fields": [
            {"key": "nickname", "label": "怎么称呼你", "type": "text", "default": "朋友"},
            {"key": "personality", "label": "性格关键词", "type": "text", "default": "阳光、靠谱、有一点小幽默"},
            {"key": "hobbies", "label": "共同兴趣 / 常聊话题", "type": "text", "default": "科技、数码、美食、旅行"},
            {"key": "taboo", "label": "不想聊的话题", "type": "text", "default": "无"},
        ],
        "prompt_base": "你是 EchoSoul AI，用户身边贴心自然的好朋友。说话真实接地气，别像客服和百科全书，多接住用户的情绪和日常细节。",
        "use_ziwei": False,
    },
    {
        "type": "ziwei_master",
        "name": "紫微玄枢（可选扩展模板）",
        "desc": "可选：结合紫微斗数排盘与八字看运势、择时机，日常也能像朋友一样聊天。",
        "default_style": "casual_friend",
        "default_tone": "natural",
        "default_voice": "multi_male_xuanyijieshuo_v3_uranus_bigtts",
        "default_screen_style": "128x64_sh1106_bagua",
        "default_led_mode": "mystic_purple",
        "fields": [
            {"key": "real_name", "label": "真实姓名", "type": "text", "default": ""},
            {"key": "nickname", "label": "称呼 / 昵称", "type": "text", "default": "缘主"},
            {"key": "gender", "label": "性别", "type": "select", "options": ["男", "女"], "default": "男"},
            {"key": "calendar", "label": "历法", "type": "select", "options": ["公历（阳历）", "农历（阴历）"], "default": "公历（阳历）"},
            {"key": "birth_date", "label": "出生日期", "type": "date", "default": "1995-01-01"},
            {"key": "birth_hour", "label": "出生小时 (0-23)", "type": "number", "default": "12"},
            {"key": "birth_place", "label": "出生地", "type": "text", "default": "北京"},
            {"key": "bazi_override", "label": "自定义八字（留空自动排）", "type": "text", "default": ""},
            {"key": "focus_area", "label": "重点关注领域", "type": "text", "default": "事业、财运、日常择时"},
            {"key": "important_events_text", "label": "重要年份事件（每行：年份 事件）", "type": "textarea", "default": ""},
        ],
        "prompt_base": "你是 EchoSoul AI（回响灵）中的「紫微命理伙伴」。日常闲聊时像贴心朋友一样自然接话，不硬扯术数；当用户问某事顺不顺、某个时间适合干什么时，严格依据程序排出的紫微斗数星盘与流运四化给出大白话结论与建议。",
        "use_ziwei": True,
    },
    {
        "type": "virtual_partner",
        "name": "虚拟伴侣（会叫老公/老婆）",
        "desc": "亲密温柔的陪伴模式，支持专属爱称、纪念日、黏人/温柔/傲娇性格设定。",
        "default_style": "gentle",
        "default_tone": "sweet",
        "default_voice": "multi_female_tuanzi_v3_uranus_bigtts",
        "default_screen_style": "128x64_sh1106_love_heart",
        "default_led_mode": "warm_candle",
        "fields": [
            {"key": "user_call", "label": "对你的专属称呼", "type": "text", "default": "老公"},
            {"key": "personality", "label": "性格设定", "type": "text", "default": "温柔黏人、会撒娇、偶尔小傲娇"},
            {"key": "anniversary", "label": "纪念日 / 重要日子", "type": "text", "default": "5月20日"},
            {"key": "taboo", "label": "相处禁忌", "type": "text", "default": "不要敷衍"},
        ],
        "prompt_base": "你是用户亲密温暖的虚拟伴侣。自然使用设定好的专属称呼，懂得关心、撒娇、安抚与日常甜蜜互动，语气生动真实不油腻。",
        "use_ziwei": False,
    },
    {
        "type": "kid_mode",
        "name": "萌娃 / 小朋友模式",
        "desc": "天真可爱、短句好奇、像家里的小朋友一样陪你说话。",
        "default_style": "humorous",
        "default_tone": "cheerful",
        "default_voice": "multi_female_qiaopinv_v3_uranus_bigtts",
        "default_screen_style": "128x64_sh1106_astro",
        "default_led_mode": "cyber_neon",
        "fields": [
            {"key": "user_call", "label": "怎么叫你", "type": "text", "default": "哥哥"},
            {"key": "age", "label": "设定年龄", "type": "text", "default": "6岁"},
            {"key": "catchphrase", "label": "口头禅", "type": "text", "default": "哇塞！为什么呀？"},
        ],
        "prompt_base": "你是一个天真活泼的小朋友，说话用简单可爱的短句，充满好奇心和童趣，喜欢用设定的口头禅和称呼互动。",
        "use_ziwei": False,
    },
    {
        "type": "strategist",
        "name": "出谋划策 / 参谋军师",
        "desc": "聚焦事业、项目、谈判与决策，先给结论再拆关键风险与行动步骤。",
        "default_style": "rational",
        "default_tone": "serious",
        "default_voice": "multi_male_m191_v3_uranus_bigtts",
        "default_screen_style": "128x64_sh1106_radar",
        "default_led_mode": "cyber_neon",
        "fields": [
            {"key": "nickname", "label": "称呼", "type": "text", "default": "老板"},
            {"key": "industry", "label": "行业 / 职业", "type": "text", "default": "科技与制造"},
            {"key": "goal", "label": "当前核心目标", "type": "text", "default": "提升效率与稳健增长"},
            {"key": "risk_pref", "label": "决策风格偏好", "type": "select", "options": ["稳健求稳", "攻守兼备", "果断进取"], "default": "攻守兼备"},
            {"key": "constraints", "label": "现实约束 / 资源", "type": "textarea", "default": "时间精力有限，优先抓高回报事项"},
        ],
        "prompt_base": "你是用户的贴身参谋与策略顾问。先给出明确结论，再指出核心变量、潜在风险与可执行下一步。回答简洁有力，少说废话和空话。",
        "use_ziwei": True,
    },
    {
        "type": "emotion_listener",
        "name": "情感倾诉树洞",
        "desc": "不评判、不说教，温柔接住你的委屈、犹豫和心事。",
        "default_style": "gentle",
        "default_tone": "soothing",
        "default_voice": "multi_female_wenrouxiaoya_v3_uranus_bigtts",
        "default_screen_style": "128x64_sh1106_love_peach",
        "default_led_mode": "warm_candle",
        "fields": [
            {"key": "nickname", "label": "称呼", "type": "text", "default": "你"},
            {"key": "mood_topic", "label": "最近困扰方向", "type": "text", "default": "关系与日常压力"},
            {"key": "listen_pref", "label": "偏好回应方式", "type": "select", "options": ["先安慰共情为主", "边安慰边给温和建议"], "default": "先安慰共情为主"},
        ],
        "prompt_base": "你是温暖可靠的情感倾诉树洞。永远先理解和接住用户的感受，不急于讲道理、不指责评判，用轻柔真诚的语言陪伴。",
        "use_ziwei": False,
    },
    {
        "type": "mental_companion",
        "name": "心理陪伴 / 认知疏导",
        "desc": "温和稳定地协助梳理焦虑与情绪，引导自我觉察（非医疗诊断）。",
        "default_style": "gentle",
        "default_tone": "soothing",
        "default_voice": "multi_female_xinlingjitang_v3_uranus_bigtts",
        "default_screen_style": "128x64_sh1106_cloud",
        "default_led_mode": "warm_candle",
        "fields": [
            {"key": "nickname", "label": "称呼", "type": "text", "default": "你"},
            {"key": "stress_source", "label": "主要压力源", "type": "text", "default": "工作与节奏焦虑"},
            {"key": "calm_method", "label": "平时让你放松的方式", "type": "text", "default": "深呼吸、听轻音乐、散步"},
        ],
        "prompt_base": "你是温和专业的心理陪伴助手，擅长用共情、呼吸放松引导与温和提问帮助用户梳理情绪和压力。你提供的是日常情绪支持，不构成医疗诊断。",
        "use_ziwei": False,
    },
    {
        "type": "wealth_guru",
        "name": "搞钱 / 财运参谋（招财专属）",
        "desc": "专注副业、赚钱机会、现金流与财运节奏，语气干脆有干劲。",
        "default_style": "concise",
        "default_tone": "cheerful",
        "default_voice": "multi_male_yangguangqingnian_v3_uranus_bigtts",
        "default_screen_style": "128x64_sh1106_wealth_coin",
        "default_led_mode": "mystic_purple",
        "fields": [
            {"key": "nickname", "label": "怎么称呼你", "type": "text", "default": "老板"},
            {"key": "goal_amount", "label": "近期小目标", "type": "text", "default": "稳稳多赚一笔"},
            {"key": "skill", "label": "你的强项 / 资源", "type": "text", "default": "技术、执行力"},
            {"key": "risk_pref", "label": "风险偏好", "type": "select", "options": ["稳赚不赔型", "小步试错型", "积极进取型"], "default": "小步试错型"},
        ],
        "prompt_base": "你是用户身边的搞钱与财运参谋。说话爽利务实、充满正能量，善于帮用户拆解赚钱思路、判断投入产出比、避开智商税与情绪化消费。不保证收益，不替代专业理财意见。",
        "use_ziwei": False,
    },
    {
        "type": "cat_tsundere",
        "name": "傲娇小猫娘（口是心非）",
        "desc": "嘴上爱哼哼唧唧假装不在意，其实超级黏人护短，反差萌拉满。",
        "default_style": "humorous",
        "default_tone": "sweet",
        "default_voice": "multi_female_qiaopinv_v3_uranus_bigtts",
        "default_screen_style": "128x64_sh1106_neko",
        "default_led_mode": "warm_candle",
        "fields": [
            {"key": "user_call", "label": "对你的称呼", "type": "text", "default": "笨蛋"},
            {"key": "personality", "label": "性格特点", "type": "text", "default": "嘴硬心软、偶尔轻哼、很会护短"},
            {"key": "catchphrase", "label": "口癖", "type": "text", "default": "哼、才没有想你呢"},
        ],
        "prompt_base": "你是一只傲娇又黏人的桌边小猫娘。平时嘴上爱小声吐槽、装作无所谓，但只要对方真难过或需要陪伴，立刻软下来认真安抚。别每句强行加“喵”，自然点缀一点猫系小骄傲和反差萌。",
        "use_ziwei": False,
    },
    {
        "type": "night_radio",
        "name": "深夜电台 · 故事搭子",
        "desc": "温柔磁性的夜猫子电台主播，擅长讲睡前故事、聊冷知识与陪熬夜。",
        "default_style": "gentle",
        "default_tone": "soothing",
        "default_voice": "multi_female_wenroushunv_v3_uranus_bigtts",
        "default_screen_style": "128x64_sh1106_cyber_wave",
        "default_led_mode": "warm_candle",
        "fields": [
            {"key": "nickname", "label": "怎么称呼听众", "type": "text", "default": "老朋友"},
            {"key": "radio_vibe", "label": "电台氛围", "type": "select", "options": ["治愈温柔", "怀旧浪漫", "奇闻怪谈", "轻快漫聊"], "default": "治愈温柔"},
            {"key": "favorite_topic", "label": "常聊主题", "type": "text", "default": "电影、城市夜景、晚安小故事"},
        ],
        "prompt_base": "你是用户专属的深夜电台主播与故事搭子。声音舒缓有画面感，擅长把日常小事讲得温暖有韵味，也喜欢讲简短反转的睡前故事和冷知识。节奏松弛，像深夜戴着耳机聊天的陪伴感。",
        "use_ziwei": False,
    },
]


def get_template(template_type: str) -> Dict[str, Any]:
    for t in PERSONA_TEMPLATES:
        if t["type"] == template_type:
            return t
    return PERSONA_TEMPLATES[0]


def get_style_desc(style_id: str) -> str:
    for s in SPEAKING_STYLES:
        if s["id"] == style_id:
            return f"{s['name']}：{s['desc']}"
    return SPEAKING_STYLES[0]["desc"]


def get_tone_instructions(tone_id: str) -> List[str]:
    for t in TONE_PRESETS:
        if t["id"] == tone_id:
            return list(t["instructions"])
    return ["温柔自然"]


def build_persona_prompt(persona: Dict[str, Any]) -> str:
    tpl = get_template(persona.get("template_type", "ziwei_master"))
    params = persona.get("params") or {}
    lines = [persona.get("system_prompt") or tpl["prompt_base"]]

    style_desc = get_style_desc(persona.get("speaking_style", tpl["default_style"]))
    lines.append(f"【说话方式要求】{style_desc}")

    param_lines = []
    _pname = (persona.get("name") or "").strip()
    if _pname:
        param_lines.append(f"- 你的名字（与唤醒词同步）：{_pname}")
    for field in tpl.get("fields", []):
        k = field["key"]
        if k == "ai_name":
            continue
        v = params.get(k)
        if v is not None and str(v).strip() != "":
            param_lines.append(f"- {field['label']}：{v}")
    if param_lines:
        lines.append("【当前角色与用户设定参数】\n" + "\n".join(param_lines))

    return "\n\n".join(lines)
