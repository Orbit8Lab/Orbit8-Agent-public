"""#165: a folder path that says nothing must not label the corpus.

A job (a Chinese Unreal Engine .po of about 1,700 unique strings) had 85%
of its strings labelled by a path rule at trusted confidence; the AI never
saw them. About three quarters became ui, hundreds of them lore, item and
skill text and item and place names:

- the rules matched substrings: `/ui` hit `UIConfig/` and `ST_UI_*`,
  `/skill` hit `SkillData`;
- a path label was never checked against its text;
- the doubt checks counted space-separated words, so every Chinese string
  "looked like a heading" and correct AI system labels were demoted.

ROWS are invented strings shaped like that job's (same folder layout,
same kinds and lengths of text, long ones cut at 160 characters), with
the type a reader would give them; the fake AI answers with that type.
The ui folders (`UI` 25, `Widget` 3) hold 28 of the 58 rows (48%; in
the job 44%).
"""
from __future__ import annotations

import json
import logging
import re

from orbit8.classify import (CONFIDENCE, DOUBTED_CONFIDENCE, MAX_RULE_SHARE,
                             MIN_TRUSTED_CONFIDENCE, classify_batch,
                             classify_by_location, looks_like_heading,
                             looks_like_prose)
from orbit8.graphs.context import classify_uniques
from orbit8.schemas import Domain, DomainLabels, UniqueString

ROWS = [
    ('u1286', '兽皮',
     '/Game/Main/UI/Localization/ST_UI_Item.ST_UI_Item',
     'item_desc'),
    ('u1287', '梨子',
     '/Game/Main/UI/Localization/ST_UI_Item.ST_UI_Item',
     'item_desc'),
    ('u1288', '盾牌',
     '/Game/Main/UI/Localization/ST_UI_Item.ST_UI_Item',
     'item_desc'),
    ('u1289', '弩箭',
     '/Game/Main/UI/Localization/ST_UI_Item.ST_UI_Item',
     'item_desc'),
    ('u1290', '鳞片',
     '/Game/Main/UI/Localization/ST_UI_Item.ST_UI_Item',
     'item_desc'),
    ('u1291', '弩',
     '/Game/Main/UI/Localization/ST_UI_Item.ST_UI_Item',
     'item_desc'),
    ('u1292', '烤鱼',
     '/Game/Main/UI/Localization/ST_UI_Item.ST_UI_Item',
     'item_desc'),
    ('u1293', '冰冻箭',
     '/Game/Main/UI/Localization/ST_UI_Item.ST_UI_Item',
     'item_desc'),
    ('u1294', '冰冻陷阱',
     '/Game/Main/UI/Localization/ST_UI_Item.ST_UI_Item',
     'item_desc'),
    ('u1295', '怪味浓汤',
     '/Game/Main/UI/Localization/ST_UI_Item.ST_UI_Item',
     'item_desc'),
    ('u1348', '灰杉林',
     '/Game/Main/UI/Localization/ST_UI_Place.ST_UI_Place',
     'map'),
    ('u1349', '回声井',
     '/Game/Main/UI/Localization/ST_UI_Place.ST_UI_Place',
     'map'),
    ('u1350', '晨雾井',
     '/Game/Main/UI/Localization/ST_UI_Place.ST_UI_Place',
     'map'),
    ('u1617', '光之壁',
     '/Game/Main/UI/Localization/ST_UI_Skill.ST_UI_Skill',
     'item_desc'),
    ('u1618', '寒霜锁链',
     '/Game/Main/UI/Localization/ST_UI_Skill.ST_UI_Skill',
     'item_desc'),
    ('u1619', '烟雾罐',
     '/Game/Main/UI/Localization/ST_UI_Skill.ST_UI_Skill',
     'item_desc'),
    ('u1402', '关于仓库',
     '/Game/Main/UI/Localization/ST_UI_Shared.ST_UI_Shared',
     'ui'),
    ('u1403', '关于暴风雪',
     '/Game/Main/UI/Localization/ST_UI_Shared.ST_UI_Shared',
     'ui'),
    ('u1404', '关于首领',
     '/Game/Main/UI/Localization/ST_UI_Shared.ST_UI_Shared',
     'ui'),
    ('u1050', '天赋',
     '/Game/Main/UI/LobbyWidget/Lobby_HeroMenu/WBP_Lobby_HeroTalent.WBP_Lobby_HeroTalent_C:WidgetTree.TextBlock_41.Text',
     'ui'),
    ('u1051', '外观',
     '/Game/Main/UI/LobbyWidget/Lobby_HeroMenu/WBP_Lobby_HeroClass.WBP_Lobby_HeroClass_C:WidgetTree.TextBlock_63.Text',
     'ui'),
    ('u1052', '阵营',
     '/Game/Main/UI/LobbyWidget/Lobby_HeroMenu/WBP_Lobby_HeroClass.WBP_Lobby_HeroClass_C:WidgetTree.TextBlock_27.Text',
     'ui'),
    ('u1053', '新手指引',
     '/Game/Main/UI/LobbyWidget/Lobby_GuideMenu/WBP_Lobby_Guide.WBP_Lobby_Guide_C:WidgetTree.WBP_Lobby_OpenBtn1.NewVar',
     'ui'),
    ('u0911', '队伍语音音量（提高队友语音大小）',
     '/Game/Main/UI/Settings/Pause/Data/DT_Options_Audio.DT_Options_Audio.队伍语音音量.Name_18_63C32ACD2289288160963464E560F81C',
     'ui'),
    ('u0912', '主菜单音乐音量',
     '/Game/Main/UI/Settings/Pause/Data/DT_Options_Audio.DT_Options_Audio.主菜单音乐音量.Name_18_63C32ACD2289288160963464E560F81C',
     'ui'),
    ('u1698', '加载资源中  {0}%',
     'Source/demo_game/Private/UI/Widget/OpenScreen/Demo_OpenScreenWidget.cpp(194)',
     'ui'),
    ('u1700', '用户协议内容缺失，请检查界面资源。',
     'Source/demo_game/Private/UI/Widget/OpenScreen/Demo_OpenScreenWidget.cpp(475)',
     'system'),
    ('u1701', '需接受用户协议后才能开始游戏。可继续阅读，或退出游戏。',
     'Source/demo_game/Private/UI/Widget/OpenScreen/Demo_OpenScreenWidget.cpp(500)',
     'system'),
    ('u0642', '守夜人需要封印裂隙阻止暴风雪降临，找出混入队伍的潜行者，击败地图中的首领阻止寒潮爆发\\n若进入了暴风雪阶段，唯一的任务就是护送雪橇到达避难所',
     '/Game/Main/Config/UIConfig/LobbyConfig/Codex/DT_Codex_Mode.DT_Codex_Mode.Codex_Mode_1.Entry_25_C1796861E26162C660E60426DF1459E0(1).Entry_25_C1796861E26162C660E60426DF1459E0.Body_5_AC919A5F934F210B0422EE9259EE41FD',
     'system'),
    ('u0643', '潜行者需要隐藏自己的身份，推进寒潮进度进入暴风雪，阻止守夜人击败首领，在暴风雪后阻止雪橇到达避难所',
     '/Game/Main/Config/UIConfig/LobbyConfig/Codex/DT_Codex_Mode.DT_Codex_Mode.Codex_Mode_1.Entry_25_C1796861E26162C660E60426DF1459E0(3).Entry_25_C1796861E26162C660E60426DF1459E0.Body_5_AC919A5F934F210B0422EE9259EE41FD',
     'system'),
    ('u0185', '游戏每天会出现多个裂隙，玩家们需要在限定时间内，对其进行封印',
     '/Game/Main/Config/UIConfig/SettingsData/Pause/Table/DT_HowToPlay_Pause.DT_HowToPlay_Pause.0.Member_22_0E9541A4E2BB8B1AE870E5F97E522B2D(0).Member_22_0E9541A4E2BB8B1AE870E5F97E522B2D.Text_5_008F9FDCB3F58824CC47B80B31588323(0).Text_5_008F9FDCB3F58824CC47B80B31588323',
     'system'),
    ('u0555', '对其他玩家使用\\n目标的下次裂隙投票会被判定为破坏票\\n若目标投出破坏票则会通知使用者',
     '/Game/Main/Config/UIConfig/LobbyConfig/Codex/DT_Codex_Item.DT_Codex_Item.NewRow.Entry_25_C1796861E26162C660E60426DF1459E0(5).Entry_25_C1796861E26162C660E60426DF1459E0.Body_5_AC919A5F934F210B0422EE9259EE41FD',
     'item_desc'),
    ('u0556', '通过收集材料制作，有概率从补给箱或敌人身上获得\\n高级盾牌可以在工坊用低级盾牌强化升级获得',
     '/Game/Main/Config/UIConfig/LobbyConfig/Codex/DT_Codex_Item.DT_Codex_Item.Codex_ARM_1.Entry_25_C1796861E26162C660E60426DF1459E0(1).Entry_25_C1796861E26162C660E60426DF1459E0.Body_5_AC919A5F934F210B0422EE9259EE41FD',
     'item_desc'),
    ('u0751', '轻攻击/使用道具',
     '/Game/Main/Config/UIConfig/SkillData/AbilityKeyHints/DT_AbilityHints.DT_AbilityHints.NewRow.MemberVar_0_1_75ABEF7CE3F7CB4866E94CEB6031A3BF',
     'ui'),
    ('u0752', '切换道具',
     '/Game/Main/Config/UIConfig/SkillData/AbilityKeyHints/DT_AbilityHints.DT_AbilityHints.NewRow_0.MemberVar_0_1_75ABEF7CE3F7CB4866E94CEB6031A3BF',
     'ui'),
    ('u0753', '打开仓库和光标',
     '/Game/Main/Config/UIConfig/SkillData/AbilityKeyHints/DT_AbilityHints.DT_AbilityHints.NewRow_1.MemberVar_0_1_75ABEF7CE3F7CB4866E94CEB6031A3BF',
     'ui'),
    ('u1689', '网络异常',
     'Source/demo_game/Private/Manager/NetworkManager/LatencyProbe.cpp(263)',
     'system'),
    ('u1690', '校验接口异常',
     'Source/demo_game/Private/Manager/NetworkManager/LatencyProbe.cpp(264)',
     'system'),
    ('u1691', '暂时无法登录',
     'Source/demo_game/Private/Manager/NetworkManager/LatencyProbe.cpp(265)',
     'system'),
    ('u0357', '未解锁',
     '/Game/Main/Config/UIConfig/LobbyConfig/Map/DT_Lobby_MapData.DT_Lobby_MapData.1.MapName_10_74D41C06424B19A2D39EE7FC54F48816',
     'system'),
    ('u0358', '被遗忘的北境哨站\\n一百年前，霜湾镇曾是雪原商队的补给站，因其灯塔终年不灭而兴盛。\\n\\n镇中心的旧钟楼下藏有一处温泉传说泉水能驱散严寒，吸引无数旅人，然而，随着裂隙的出现，一场暴风雪即将吞没整座小镇--泉水结冰，风雪中开始出现模糊的身影，居民接连失踪。如今，这座小镇只剩下结霜的栈桥、被积雪压弯的屋檐，以及徘徊的风',
     '/Game/Main/Config/UIConfig/LobbyConfig/Map/DT_Lobby_MapData1.DT_Lobby_MapData1.Map_001.MapIntro_12_348BFA69BFD945C497E4D27CB7D32310',
     'dialogue'),
    ('u0775', '你已当选为队长',
     '/Game/Main/Config/UIConfig/Subtitles/DT_RoleDetail.DT_RoleDetail.Captain0.Text_1_5_93A644DEE8B2B20998BA6FAA60304B1A',
     'dialogue'),
    ('u0776', '当选队长后灯塔会为你提供庇护，减少受到的伤害，并在地图上帮你进行标记，在想要的位置集合队友或阻止队友前往某个位置，同时可以为你周围的队友恢复体温',
     '/Game/Main/Config/UIConfig/Subtitles/DT_RoleDetail.DT_RoleDetail.Captain1.Text_1_5_93A644DEE8B2B20998BA6FAA60304B1A',
     'dialogue'),
    ('u0777', '致命的寒潮沿着河道蔓延开来，镇上各处出现了不同程度的冰封。为了保护镇上的居民，我通过灯塔向守夜人发出了求救，谁想到潜行者混在其中。',
     '/Game/Main/Config/UIConfig/Subtitles/DT_Subtitles_intro.DT_Subtitles_intro.0.Text_1_5_93A644DEE8B2B20998BA6FAA60304B1A',
     'dialogue'),
    ('u0842', '坚固的盾牌，可以格挡大量伤害',
     '/Game/Main/Item/DT_ArmorAssets.DT_ArmorAssets.ARM_003.ItemDescription',
     'item_desc'),
    ('u0843', '念出卷轴咒语，隐去身形',
     '/Game/Main/Item/DT_ScrollAssets.DT_ScrollAssets.SCR_007.ItemDescription',
     'item_desc'),
    ('u0844', '隐形卷轴',
     '/Game/Main/Item/DT_ScrollAssets.DT_ScrollAssets.SCR_007.ItemName',
     'item_desc'),
    ('u0721', '暴风雪来袭',
     '/Game/Main/Config/UIConfig/Notification/DT_Notifications_Main.DT_Notifications_Main.Storm_Start.StaticMessage1',
     'system'),
    ('u0722', '体温略微下降',
     '/Game/Main/Config/UIConfig/Notification/DT_Notifications_Main.DT_Notifications_Main.Boss_HealthHigh.StaticMessage2',
     'system'),
    ('u0723', '即将失去意识',
     '/Game/Main/Config/UIConfig/Notification/DT_Notifications_Main.DT_Notifications_Main.Boss_HealthLow.StaticMessage2',
     'system'),
    ('u0816', '潜行者可透视其他玩家和裂隙',
     '/Game/Main/GAS/Data/DT_Skill.DT_Skill.Spell_001.SkillDetail',
     'item_desc'),
    ('u0817', '伪装后阵营改变且体温不会自然下降，所有近战攻击可吸取命中目标的体温',
     '/Game/Main/GAS/Data/DT_Skill.DT_Skill.Spell_002.SkillDetail',
     'item_desc'),
    ('u0376', '等级不够，无法进入该房间',
     '/Game/Main/Config/UIConfig/LobbyConfig/Tips/DT_Lobby_Tips.DT_Lobby_Tips.ErrorCatalog.RoomLevelLow.TipsText_18_FBEEC827EC85BCA52E641DFAD5A76489',
     'system'),
    ('u0380', '玩家不足，无法开始对局',
     '/Game/Main/Config/UIConfig/LobbyConfig/Tips/DT_Lobby_Tips.DT_Lobby_Tips.ErrorCatalog.RoomTooFewPlayers.TipsText_18_FBEEC827EC85BCA52E641DFAD5A76489',
     'system'),
    ('u0385', '金币不足',
     '/Game/Main/Config/UIConfig/LobbyConfig/Tips/DT_Lobby_Tips.DT_Lobby_Tips.ErrorCatalog.ShopNoCurrency.TipsText_18_FBEEC827EC85BCA52E641DFAD5A76489',
     'system'),
    ('u0387', '道具已售罄/数量不足',
     '/Game/Main/Config/UIConfig/LobbyConfig/Tips/DT_Lobby_Tips.DT_Lobby_Tips.ErrorCatalog.ShopUnavailable.TipsText_18_FBEEC827EC85BCA52E641DFAD5A76489',
     'system'),
    ('u0417', '邀请已失效或正在处理其他邀请，请稍后再试',
     '/Game/Main/Config/UIConfig/LobbyConfig/Tips/DT_Lobby_Tips.DT_Lobby_Tips.Social.BadInvite.TipsText_18_FBEEC827EC85BCA52E641DFAD5A76489',
     'system'),
    ('u0427', '服务器参数无效',
     '/Game/Main/Config/UIConfig/LobbyConfig/Tips/DT_Lobby_Tips.DT_Lobby_Tips.Native.SessionSubsystem.Text_0a1b2c3d.TipsText_18_FBEEC827EC85BCA52E641DFAD5A76489',
     'system'),
]

TYPE = {uid: domain for uid, _text, _path, domain in ROWS}
TEXT = {uid: text for uid, text, _path, _domain in ROWS}
#: the type per game key (msgctxt), as `_uniques` and `_po` number them
KEYED = {f"9F3A{i:04X}": TYPE[uid] for i, (uid, *_r) in enumerate(ROWS)}
ITEM_NAMES = [f"u{n}" for n in range(1286, 1296)]      # ST_UI_Item
PLACE_NAMES = ["u1348", "u1349", "u1350"]               # ST_UI_Place
UICONFIG_LORE = ["u0642", "u0643", "u0185", "u0555", "u0556"]
SKILLDATA_HINTS = ["u0751", "u0752", "u0753"]
CJK_ERRORS = ["u1689", "u1690", "u1691", "u0376", "u0380", "u0385",
              "u0387", "u0417", "u0427"]
SUBTITLES = ["u0775", "u0776", "u0777"]
ITEM_FOLDER = ["u0842", "u0843", "u0844"]
NOTIFICATIONS = ["u0721", "u0722", "u0723"]


class FakeAI:
    """Answers each key with the type in `answers` (else ui) and records
    which keys it was asked about."""
    name, model, tokens_spent = "fake", "test", 0.0

    def __init__(self, answers):
        self.answers, self.asked = answers, []

    def complete(self, system, user, *, temperature=0.0, max_tokens=2000):
        if "domain label" not in system:          # the style analyst
            return json.dumps({"genre": ["rpg"], "sample_size": 1,
                               "per_locale_notes": {"en": ""}})
        keys = re.search(r"exactly these keys, once each: (.*)$", user,
                         re.S).group(1).strip().split(", ")
        self.asked += keys
        return json.dumps({"items": [
            {"key": k, "domain": self.answers.get(k, "ui"),
             "confidence": 0.9} for k in keys]})


def _classify(provider=None, rows=ROWS):
    return classify_batch([(uid, text, path) for uid, text, path, _ in rows],
                          provider=provider)


# ------------------------------------------------------ whole folders

def test_rules_match_whole_folder_names_not_substrings():
    for path in (
            # `/ui` used to hit these
            "/Game/Main/Config/UIConfig/LobbyConfig/Codex/DT_Codex_Mode."
            "DT_Codex_Mode.Codex_Mode_1.Entry",
            "/Game/Main/Localization/ST_UI_Item.ST_UI_Item",
            # `/skill` and `/ability` used to hit these
            "/Game/Main/Config/UIConfig/SkillData/AbilityKeyHints/"
            "DT_AbilityHints.DT_AbilityHints.NewRow.MemberVar_0",
            "/Game/LobbyWidget/W.W_C:WidgetTree.Text",
            "/Game/Main/Config/ObjectiveSystem/DT_Obj.DT_Obj.Obj_1.Desc",
            "Source/demo_game/Private/Manager/Net.cpp(12)"):
        assert classify_by_location(path) is None, path
    # plainly meaningful folders still decide
    for path, domain in (
            ("/Game/Dialogue/Act1/NPC_Greeting.NPC_Greeting", Domain.DIALOGUE),
            ("/Game/Main/Config/UIConfig/Subtitles/DT_Subtitles_intro."
             "DT_Subtitles_intro.0.Text", Domain.DIALOGUE),
            ("/Game/Quest/Main/Q1.Q1_C:Title", Domain.DIALOGUE),
            ("/Game/Quests_Act2/Q1.Q1_C:Title", Domain.DIALOGUE),
            ("/Game/Main/Item/DT_ArmorAssets.DT_ArmorAssets.ARM_003."
             "ItemDescription", Domain.ITEM_DESC),
            ("/Game/Errors/Net.Net_C:Lost", Domain.SYSTEM),
            ("/Game/UI/Menu/Main.Main_C:Title", Domain.UI),
            ("Source/game/Private/UI/Widget/Open.cpp(674)", Domain.UI)):
        assert classify_by_location(path)[0] == domain, path
    # the deepest folder decides: a map widget's tooltips are places
    hit = classify_by_location(
        "/Game/Main/UI/TabView/Map/WBP_Map.WBP_Map_C:WidgetTree.Img.Tip")
    assert hit == (Domain.MAP, "path folder 'Map'")


def test_job_strings_no_folder_speaks_for_are_left_to_the_ai():
    labels = _classify()
    for uid in UICONFIG_LORE + SKILLDATA_HINTS + CJK_ERRORS:
        assert labels[uid].source == "fallback", (uid, labels[uid])
    # SkillData key hints are not item_desc by path
    assert all(labels[u].domain != Domain.ITEM_DESC for u in SKILLDATA_HINTS)


# ------------------------------------------------- CJK-aware checks

def test_prose_and_headings_are_recognised_in_chinese():
    for uid in UICONFIG_LORE + ["u0358", "u0776", "u0777"]:
        assert looks_like_prose(TEXT[uid]), TEXT[uid]
    for text in ("梨子", "关于仓库", "队伍语音音量（提高队友语音大小）",
                 "用户协议内容缺失，请检查界面资源。", "金币不足"):
        assert not looks_like_prose(text), text
    for text in ("新手指引", "关于暴风雪", "阵营", "主菜单音乐音量"):
        assert looks_like_heading(text), text
    # short system messages are not headings: no demotion (#165)
    for uid in CJK_ERRORS:
        assert not looks_like_heading(TEXT[uid]), TEXT[uid]
    assert not looks_like_heading("金币不足")
    assert not looks_like_heading("服务器参数无效")
    assert not looks_like_heading("连接超时。")
    # the English checks are unchanged
    assert looks_like_heading("Map details")
    assert not looks_like_heading("Closed.")


def test_correct_ai_system_labels_on_short_cjk_errors_stay_trusted():
    labels = classify_batch([(u, TEXT[u], "") for u in CJK_ERRORS],
                            provider=FakeAI(TYPE))
    for uid in CJK_ERRORS:
        assert labels[uid].domain == Domain.SYSTEM
        assert labels[uid].confidence == CONFIDENCE["llm"], TEXT[uid]
        assert labels[uid].trusted
    # a real heading the AI calls system is still doubted
    heading = classify_batch([("h", "新手指引", "")],
                             provider=FakeAI({"h": "system"}))
    assert heading["h"].confidence == DOUBTED_CONFIDENCE


def test_a_sentence_under_a_ui_or_map_folder_goes_to_the_ai():
    rows = [("w1", "需接受用户协议后才能开始游戏。可继续阅读，或退出游戏。",
             "Source/game/Private/UI/Widget/OpenScreen/Open.cpp(500)"),
            ("w2", "跳过", "Source/game/Private/UI/Widget/OpenScreen/"
                         "Open.cpp(317)"),
            ("m1", TEXT["u0358"], "/Game/Main/Config/UIConfig/LobbyConfig"
                                  "/Map/DT_Lobby_MapData1.DT_Lobby_MapData1."
                                  "Map_001.MapIntro_12")]
    dry = classify_batch(rows)
    assert dry["w2"].source == "location" and dry["w2"].trusted
    for key in ("w1", "m1"):
        # no AI here: the folder's type is kept, below trust, for review
        assert dry[key].source == "location" and not dry[key].trusted
        assert dry[key].confidence == DOUBTED_CONFIDENCE
        assert "reads as a sentence" in dry[key].evidence
        assert dry[key].note == dry[key].evidence
    assert dry["w1"].domain == Domain.UI and dry["m1"].domain == Domain.MAP
    assert "path folder 'Widget' not used" in dry["w1"].evidence
    assert "path folder 'Map' not used" in dry["m1"].evidence
    ai = FakeAI({"w1": "system", "m1": "dialogue"})
    labels = classify_batch(rows, provider=ai)
    assert sorted(ai.asked) == ["m1", "w1"]
    assert labels["w1"].source == "llm" and labels["w1"].domain == Domain.SYSTEM
    assert labels["w1"].note and "folder 'Widget'" in labels["w1"].note
    assert labels["m1"].domain == Domain.DIALOGUE


# --------------------------------------------- switching to the AI

def test_a_folder_that_decides_most_of_the_job_is_switched_to_the_ai(caplog):
    ai = FakeAI(TYPE)
    with caplog.at_level(logging.WARNING, logger="orbit8.classify"):
        labels = _classify(ai)

    [switch] = labels.switched_to_ai
    assert switch["rule"] == "folders → ui" and switch["domain"] == "ui"
    assert switch["folders"] == {"UI": 25, "Widget": 3}
    assert switch["strings"] == 28
    assert switch["share"] == round(28 / len(ROWS), 3) > MAX_RULE_SHARE
    assert "decided 48% of the project (28 of 58 strings)" in switch["reason"]
    assert len(switch["examples"]) == 3
    assert any("folders → ui (folders UI 25, Widget 3)" in r.getMessage()
               and "AI classifier" in r.getMessage() for r in caplog.records)

    # ST_UI_Item names: item_desc, decided by the AI, saying why
    for uid in ITEM_NAMES:
        label = labels[uid]
        assert (label.domain, label.source) == (Domain.ITEM_DESC, "llm")
        assert ("path folder 'UI': path rule folders → ui rejected for "
                "this project" in label.note)
    assert {labels[u].domain for u in PLACE_NAMES} == {Domain.MAP}
    # lore under UIConfig is not ui
    for uid in UICONFIG_LORE:
        assert labels[uid].domain != Domain.UI and labels[uid].source == "llm"
    # folders that hold were not overruled, and the AI was not asked
    for uids, domain in ((SUBTITLES, Domain.DIALOGUE),
                         (ITEM_FOLDER, Domain.ITEM_DESC),
                         (NOTIFICATIONS, Domain.SYSTEM)):
        for uid in uids:
            assert (labels[uid].domain, labels[uid].source) == (
                domain, "location")
            assert labels[uid].note is None
            assert uid not in ai.asked
    # a system message under UI/Widget is one sentence: the AI decides it
    assert (labels["u1700"].domain, labels["u1700"].source) == (
        Domain.SYSTEM, "llm")
    # every trusted label is right, but one: a map slot named "未解锁"
    # ("not unlocked") under the folder `Map` stays map, as that folder says
    wrong = [u for u, label in labels.items()
             if label.domain != Domain(TYPE[u]) and label.trusted]
    assert wrong == ["u0357"]


def test_a_folder_whose_strings_are_mostly_sentences_is_switched():
    rows = ([(f"s{i}", "旅行者，前方的道路已经被封锁了。请从东边绕行，"
                       f"那里有我们的营地和补给。第{i}号",
              f"/Game/UI/Lore/Page{i}.Page{i}") for i in range(4)]
            + [(f"b{i}", f"按钮{i}", f"/Game/UI/B{i}.B{i}")
               for i in range(8)]
            + [(f"d{i}", f"你好，旅行者{i}。", f"/Game/Dialogue/D{i}.D{i}")
               for i in range(30)])
    labels = classify_batch(rows)
    [switch] = labels.switched_to_ai
    assert switch["folders"] == {"UI": 12}
    assert switch["misfit_share"] == round(4 / 12, 3)
    assert "4 of its 12 strings (33%) read as sentences" in switch["reason"]
    assert "decided" not in switch["reason"]           # 12 of 42 is not much
    # no AI here: kept as ui below trust, for review
    assert all((labels[f"b{i}"].source, labels[f"b{i}"].trusted)
               == ("location", False) for i in range(8))
    # a dialogue folder deciding 71% of a project is normal: not checked
    assert all(labels[f"d{i}"].source == "location" for i in range(30))


def test_folders_that_hold_label_deterministically_without_the_ai():
    rows = ([(f"d{i}", f"很久以前，这片土地被迷雾笼罩，村民们世代守护着那口古井，"
                       f"直到第{i}个冬天。", f"/Game/Dialogue/Act1/D{i}.D{i}")
             for i in range(12)]
            + [(f"q{i}", f"前往村口找到铁匠{i}", f"/Game/Quest/Q{i}.Q{i}")
               for i in range(10)]
            + [(f"b{i}", f"选项{i}", f"/Game/UI/Menu/B{i}.B{i}")
               for i in range(10)])
    ai = FakeAI({})
    labels = classify_batch(rows, provider=ai)
    assert labels.switched_to_ai == [] and ai.asked == []
    assert {labels[f"d{i}"].domain for i in range(12)} == {Domain.DIALOGUE}
    assert all(label.source == "location" and label.trusted
               for label in labels.values())


def test_without_an_ai_the_switched_strings_route_to_review():
    labels = _classify(provider=None)
    assert labels.switched_to_ai[0]["rule"] == "folders → ui"
    for uid in ITEM_NAMES:
        label = labels[uid]
        # what the folder said, below trust: reviewed, not "unclassified"
        assert (label.domain, label.source) == (Domain.UI, "location")
        assert label.confidence < MIN_TRUSTED_CONFIDENCE
        assert "rejected for this project" in label.evidence
        assert "the folder's type is kept for review" in label.note


# ----------------------------------------------- recorded in CONTEXT

def _uniques():
    return [UniqueString(uid=uid, text=text, keys=[f"9F3A{i:04X}"],
                         context=path)
            for i, (uid, text, path, _d) in enumerate(ROWS)]


def test_context_records_the_switch_and_a_note_per_string():
    labels, fingerprint = classify_uniques(_uniques(), provider=FakeAI(KEYED))
    assert fingerprint
    [switch] = labels.switched_to_ai
    assert (switch.rule, switch.strings) == ("folders → ui", 28)
    assert switch.reason and len(switch.examples) == 3
    by_uid = {i.key: i for i in labels.items}
    assert by_uid["u1286"].source == "llm"
    assert by_uid["u1286"].domain == Domain.ITEM_DESC
    assert "rejected for this project" in by_uid["u1286"].note
    assert by_uid["u0775"].note is None                 # Subtitles held
    # the artifact round-trips, and labels written before #165 still load
    again = DomainLabels.model_validate_json(labels.model_dump_json())
    assert again.switched_to_ai[0].folders == {"UI": 25, "Widget": 3}
    old = DomainLabels.model_validate(
        {"items": [{"key": "u1", "domain": "ui", "confidence": 0.9,
                    "source": "location"}]})
    assert old.switched_to_ai == [] and old.items[0].note is None


# ------------------------------------------ where a person sees why

def _po(rows) -> str:
    def esc(text):
        return text.replace("\\", "\\\\").replace('"', '\\"').replace(
            "\r", "\\r").replace("\n", "\\n")
    out = ['msgid ""', 'msgstr ""',
           '"Content-Type: text/plain; charset=UTF-8\\n"', ""]
    for i, (_uid, text, path, _d) in enumerate(rows):
        out += [f"#: {path}", f'msgctxt "9F3A{i:04X}"',
                f'msgid "{esc(text)}"', 'msgstr ""', ""]
    return "\n".join(out)


def _job_at_sa(tmp_path):
    """A dry-run job of ROWS, stopped at the Source analysis review."""
    from orbit8.controller import Job
    from orbit8.schemas import IntakeBrief
    src = tmp_path / "game.po"
    src.write_text(_po(ROWS), encoding="utf-8")
    job = Job.init(tmp_path / "jobs", "path-trust", intake=IntakeBrief(
        game="G", source_lang="zh", target_locales=["en"]),
        source_files=[str(src)], pilot_size=2, source_review=True)
    for _ in range(20):
        stage = job.derive()
        if stage.gate == "G0":
            job.approve("G0", by="pm")
        elif stage.gate == "SA":
            break
        else:
            job.next_step(dry_run=True)
    assert job.derive().gate == "SA"
    return job


def test_the_reason_reaches_the_report_gate_chat_and_run_report(tmp_path):
    from orbit8 import gaps
    from orbit8 import source_analysis as sa
    from orbit8.orchestrator import ChatOrchestrator
    from orbit8.server import run_reports

    job = _job_at_sa(tmp_path)

    labels = job.store.read(2, "domain_labels", DomainLabels)
    [switch] = labels.switched_to_ai
    assert switch.rule == "folders → ui" and switch.strings == 28
    # Source analysis: the report, and a note on each string
    report = job.store.read(2, "source_report", sa.SourceReport)
    assert report.switched_to_ai[0]["rule"] == "folders → ui"
    apple = next(r for r in sa.strings(job) if r["text"] == "梨子")
    assert "rejected for this project" in apple["note"]
    # the SA gate warning says which rule, why, and shows examples
    [line] = [w for w in job.gate_warnings("SA") if "path rule" in w]
    assert line.startswith("The path rule folders → ui (folders UI 25, "
                           "Widget 3) was not used for its 28 strings: it "
                           "alone decided 48%")
    assert "AI classifier" in line and "Examples: “" in line
    # the stage drawer and the chat agent's job facts
    facts = gaps.stage_facts(job)["CONTEXT"]["switched_to_ai"]
    assert facts[0]["folders"] == {"UI": 25, "Widget": 3}
    assert facts[0]["reason"]
    chat = ChatOrchestrator(job, provider=None, operator="t")._job_facts()
    assert "[job facts] The path rule folders → ui (folders UI 25" in chat
    # the run report posted when the run stops at the review
    posted = run_reports.message(job, {"kind": "pipeline", "status": "ok",
                                       "gate": "SA", "action": "review"})
    assert "it alone decided 48% of the project" in posted


# ------------------------------------------------- review of #169


def test_a_new_version_keeps_a_rule_dropped_for_the_project(tmp_path,
                                                            monkeypatch):
    """A version of 9 new item names under the UI folder: alone they are
    too few to judge the rule, but the project dropped it already."""
    from orbit8 import drop_apply as da
    job = _job_at_sa(tmp_path)
    uid_of = {u.text: u.uid for u in job._uniques()}
    fresh = frozenset(uid_of[TEXT[u]] for u in ITEM_NAMES[:9])
    monkeypatch.setattr(da, "new_uids", lambda _job: fresh)
    job.store.save_control({**job.control, "drop_round": {"n": 2}})

    da.classify(job, None)                              # dry run: no AI
    labels = job.store.read(2, "domain_labels", DomainLabels)
    by_uid = {i.key: i for i in labels.items}
    for uid in fresh:
        item = by_uid[uid]
        assert (item.domain, item.source) == (Domain.UI, "location")
        assert item.confidence < MIN_TRUSTED_CONFIDENCE      # not 0.9
        assert "rejected earlier for this project" in item.note
    # one entry: the project's, with this version's strings added
    [switch] = labels.switched_to_ai
    assert switch.rule == "folders → ui" and switch.strings == 28 + 9
    assert switch.reason == "it alone decided 48% of the project " \
                           "(28 of 58 strings)"

    da.classify(job, FakeAI(KEYED))                     # with the AI
    by_uid = {i.key: i for i in
              job.store.read(2, "domain_labels", DomainLabels).items}
    assert {by_uid[u].domain for u in fresh} == {Domain.ITEM_DESC}
    assert {by_uid[u].source for u in fresh} == {"llm"}


def test_the_share_is_measured_on_the_whole_project():
    from orbit8.schemas import DomainLabelItem
    batch = [UniqueString(uid=f"n{i}", text=f"按钮{i}", keys=[f"K{i}"],
                          context=f"/Game/UI/B{i}.B{i}") for i in range(15)]
    batch += [UniqueString(uid=f"m{i}", text=f"你好{i}", keys=[f"M{i}"],
                           context=f"/Game/Dialogue/D{i}.D{i}")
              for i in range(5)]
    # alone, 15 of 20 is 75%; in a project of 200 it is 7.5%
    calm = DomainLabels(items=[DomainLabelItem(
        key=f"o{i}", domain=Domain.DIALOGUE, confidence=0.9,
        source="location") for i in range(180)])
    labels, _ = classify_uniques(batch, others=calm)
    assert labels.switched_to_ai == []
    # 15 here + 300 ui folder labels already in a project of 620: 51%
    busy = DomainLabels(items=[DomainLabelItem(
        key=f"o{i}", domain=Domain.UI if i < 300 else Domain.DIALOGUE,
        confidence=0.9, source="location") for i in range(600)])
    labels, _ = classify_uniques(batch, others=busy)
    [switch] = labels.switched_to_ai
    assert "decided 51% of the project (315 of 620 strings)" in switch.reason
    assert switch.strings == 15


def test_merged_switches_keep_the_first_reason_and_add_up():
    from orbit8.classify import merge_switches
    old = [{"rule": "folders → ui", "domain": "ui", "folders": {"UI": 700},
            "strings": 700, "share": 0.432, "misfit_share": 0.05,
            "reason": "it alone decided 43% of the project",
            "examples": ["a", "b"]}]
    new = [{"rule": "folders → ui", "domain": "ui",
            "folders": {"UI": 20, "HUD": 5}, "strings": 25, "share": 0.9,
            "misfit_share": 0.0, "reason": "rejected earlier",
            "examples": ["c", "d"]},
           {"rule": "folders → map", "domain": "map", "folders": {"Map": 12},
            "strings": 12, "share": 0.1, "misfit_share": 0.5,
            "reason": "6 of its 12 strings", "examples": []}]
    ui, map_ = merge_switches(old, new)
    assert (ui["strings"], ui["share"], ui["reason"]) == (
        725, 0.432, "it alone decided 43% of the project")
    assert ui["folders"] == {"UI": 720, "HUD": 5}
    assert ui["examples"] == ["a", "b", "c"]
    assert map_["rule"] == "folders → map"
    assert old[0]["strings"] == 700                       # not changed


def test_a_ui_tree_split_into_folders_counts_as_one_rule():
    rows = ([(f"a{i}", f"Btn{i}", f"/Game/UI/Widgets/W{i}.W{i}")
             for i in range(15)]
            + [(f"b{i}", f"Hud{i}", f"/Game/UI/HUD/H{i}.H{i}")
               for i in range(15)]
            + [(f"c{i}", f"Menu{i}", f"/Game/UI_Common/Menu/M{i}.M{i}")
               for i in range(15)]
            + [(f"d{i}", f"Line {i}", f"/Game/Dialogue/D{i}.D{i}")
               for i in range(5)])
    labels = classify_batch(rows)
    [switch] = labels.switched_to_ai
    assert switch["rule"] == "folders → ui" and switch["strings"] == 45
    assert switch["folders"] == {"Widgets": 15, "HUD": 15, "Menu": 15}
    assert "decided 90% of the project (45 of 50 strings)" in switch["reason"]
    assert not any(lbl.trusted and lbl.domain == Domain.UI
                   for lbl in labels.values())


def test_korean_sentences_end_with_ascii_punctuation():
    for text in ("연결이 끊어졌습니다.", "저장하시겠습니까?"):
        assert not looks_like_heading(text), text
    from orbit8.classify import looks_like_sentence
    assert looks_like_sentence("아이템을 장착하면 공격력이 증가합니다.")
    assert looks_like_heading("기본 조작")
    assert not looks_like_sentence("기본 조작")
    # a correct AI system label on a Korean error is not demoted
    labels = classify_batch([("k", "연결이 끊어졌습니다.", "")],
                            provider=FakeAI({"k": "system"}))
    assert labels["k"].confidence == CONFIDENCE["llm"]
    # a Korean sentence under a ui folder goes to the AI
    labels = classify_batch(
        [("s", "아이템을 장착하면 공격력이 증가합니다.", "/Game/UI/T.T")],
        provider=FakeAI({"s": "item_desc"}))
    assert (labels["s"].domain, labels["s"].source) == (
        Domain.ITEM_DESC, "llm")
    # "1." numbering in Chinese is not a sentence end
    assert looks_like_heading("1.击败所有Boss")


def test_mixed_folders_are_found_with_backslashes_too():
    assert classify_by_location(r"Content\Help\UI\ST_Help.ST_Help") is None
    assert classify_by_location("Content/Help/UI/ST_Help.ST_Help") is None
    assert classify_by_location(r"Content\UI\ST_Main.ST_Main")[0] == Domain.UI


def test_folder_names_may_hold_spaces_and_references_still_split():
    from orbit8.classify import location_rule
    # "Quest Log" is one folder, and matches nothing
    assert location_rule("/Game/UI/Quest Log/ST_QL.ST_QL") == (
        "UI", Domain.UI)
    assert location_rule("/Game/Quest Log/ST_QL.ST_QL") is None
    # several references: gettext line numbers, or a new path
    assert location_rule("src/ui/menu.c:123 src/dialog/x.c:4") == (
        "dialog", Domain.DIALOGUE)
    assert location_rule("Source/a/Dialogue/W.cpp(674) Source/b/UI/X.cpp(3)"
                         ) == ("UI", Domain.UI)
    assert location_rule("/Game/Dialogue/A.A /Game/UI/B.B") == (
        "UI", Domain.UI)
    # UE object paths keep their spaces
    assert location_rule("/Game/Dialogue/W.W_C:BP_Tip [Script Bytecode]") == (
        "Dialogue", Domain.DIALOGUE)


class FailingAI(FakeAI):
    """Writes the style brief, fails every classification."""

    def complete(self, system, user, **kwargs):
        if "domain label" in system:
            raise RuntimeError("provider down")
        return super().complete(system, user, **kwargs)


def test_a_failed_ai_does_not_fail_a_job_the_folders_would_have_passed(
        tmp_path, caplog):
    from orbit8.graphs.context import ContextConfig, run_context_stage
    from orbit8.memory import RunDB
    cfg = ContextConfig(game="G", source_lang="zh", target_locales=["en"])
    with caplog.at_level(logging.WARNING, logger="orbit8.classify"):
        _brief, labels, _fp = run_context_stage(
            FailingAI({}), cfg, _uniques(), RunDB(tmp_path / "en.db"))
    by_uid = {i.key: i for i in labels.items}
    for uid in ITEM_NAMES:
        item = by_uid[uid]
        assert (item.domain, item.source) == (Domain.UI, "location")
        assert item.confidence < MIN_TRUSTED_CONFIDENCE
        assert "no AI label, so the folder's type is kept" in item.note
    # only strings no rule placed count as unclassified (19 of 58)
    assert sum(i.source == "fallback" for i in labels.items) == 19
    assert any("the AI gave no label for" in r.getMessage()
               for r in caplog.records)


def test_reclassify_with_ai_keeps_notes_and_does_not_repeat_the_switch(
        tmp_path):
    from orbit8 import source_analysis as sa
    from orbit8.server import run_reports
    job = _job_at_sa(tmp_path)
    lore = next(r for r in sa.strings(job) if r["text"] == TEXT["u0642"])
    result = sa.reclassify_uids(job, [lore["uid"]],
                                FakeAI({lore["uid"]: "ui"}))
    assert result["relabelled"] == 1
    item = next(i for i in job.store.read(2, "domain_labels",
                                          DomainLabels).items
                if i.key == lore["uid"])
    assert item.note == "labelled ui but reads as prose: check it"
    text = run_reports.message(job, {"kind": "task", "status": "ok",
                                     "label": "Re-classify",
                                     "result": result})
    assert "path rule" not in text
    assert "read like sentences" in text          # other warnings still show
