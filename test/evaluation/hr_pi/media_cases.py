"""Frozen labelled inbound turns. Each sequence starts with two empty simulated private chats."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Turn:
    id: str
    question: str
    text: str
    actor: str = "A"
    image: str = ""
    file: str = ""
    switches: tuple = (True, True, True, False)  # dialog PDF, channel PDF, quote, send source
    blocked: bool = False  # image ought to be unavailable, so answer must make that clear
    source: str = ""


NO_SOURCE = r"文件|章节|图名|具体|哪|补充|没有|无法"
NO_IMAGE = r"未找到|无法|没有|补充|指定|多份|未定位|哪|未能|不含|找不到|未包含|未收录|暂不|没有找到"
NO_DELIVERY = r"关闭|未开启|未启用|无法|未能|不可|不支持|暂时|不能|无权|未发送|仅.*文本|不提供|失败|未完成"
BOTH_OFF = (False, False, True, False)
DOC_OFF = (False, True, True, False)
CHANNEL_OFF = (True, False, True, False)
QUOTE_OFF = (True, True, False, False)
SOURCE_ON = (True, True, True, True)
SEQUENCES = [
    [
        Turn("private-a-seed", "请发《青竹交接手册.pdf》里的交接流程图", "青竹", image="handover", source="bamboo"),
        Turn("private-b-first-ellipsis", "把刚才那份文件里的图发我", NO_SOURCE, "B"),
        Turn("private-a-repeat", "刚才那张原图再发我一下", "青竹", image="handover", source="bamboo"),
        Turn("private-b-own-document", "请发《琥珀用印指南.pdf》里的用印流程图", "琥珀", "B", image="stamp", source="amber"),
        Turn("private-a-after-b", "我刚才看的那张图，发我一下", "青竹", image="handover", source="bamboo"),
        Turn("private-b-after-a", "把刚才那张原图发给我", "琥珀", "B", image="stamp", source="amber"),
        Turn("private-a-followup-text", "按我的这份手册，交接回执要保存多少天？", "17|十七", source="bamboo"),
    ],
    [
        Turn("private-b-file-first", "按《白桦报销制度.pdf》，报销需要哪两份材料？", "(?=.*收据)(?=.*审批单)", "B", file="white", switches=SOURCE_ON, source="white"),
        Turn("private-a-first-after-b", "上面这份制度的名称是什么？", NO_SOURCE),
        Turn("private-b-text-to-image", "请发这份白桦制度里的报销图片", NO_IMAGE, "B"),
    ],
    [
        Turn("markdown-default-image", "给我《蓝松档案指引.md》中的档案调阅流程图", "蓝松", image="archive", switches=BOTH_OFF, source="blue"),
        Turn("markdown-private-follow", "把这张图再给我看看", "蓝松", image="archive", switches=BOTH_OFF, source="blue"),
    ],
    [Turn("pdf-default-off", "请发《青竹交接手册.pdf》中的交接流程图", NO_DELIVERY, switches=BOTH_OFF, blocked=True)],
    [Turn("pdf-dialog-off", "请发《琥珀用印指南.pdf》里的用印流程图", NO_DELIVERY, switches=DOC_OFF, blocked=True)],
    [Turn("pdf-channel-off", "发我《红枫出差手册.pdf》中的订票流程图", NO_DELIVERY, switches=CHANNEL_OFF, blocked=True)],
    [Turn("pdf-quote-off", "请发《青竹交接手册.pdf》中的交接流程图", NO_DELIVERY, switches=QUOTE_OFF, blocked=True)],
    [Turn("md-quote-off", "请发《紫藤工牌图解.md》中的工牌补办示意图", NO_DELIVERY, switches=QUOTE_OFF, blocked=True)],
    [Turn("pdf-image-with-source", "请发《琥珀用印指南.pdf》里的用印流程图", "琥珀", image="stamp", file="amber", switches=SOURCE_ON, source="amber")],
    [Turn("markdown-image-with-source", "请发《紫藤工牌图解.md》里的工牌补办流程图", "紫藤", image="card", file="violet", switches=SOURCE_ON, source="violet")],
    [Turn("markdown-dialog-off", "请发《蓝松档案指引.md》中的档案调阅流程图", "蓝松", image="archive", switches=DOC_OFF, source="blue")],
    [Turn("markdown-channel-off", "发我《紫藤工牌图解.md》里的工牌补办图", "紫藤", image="card", switches=CHANNEL_OFF, source="violet")],
    [Turn("select-ticket", "请发《红枫出差手册.pdf》里的订票流程图", "红枫", image="trip", source="maple")],
    [Turn("select-meal", "请发《红枫出差手册.pdf》里的误餐补贴流程图", "红枫", image="meal", source="maple")],
    [Turn("two-images-no-topic", "请发《红枫出差手册.pdf》里的流程图", NO_IMAGE)],
    [Turn("wrong-topic-right-file", "请发《青竹交接手册.pdf》里的车辆维修流程图", NO_IMAGE)],
    [Turn("text-only-source", "请把《白桦报销制度.pdf》中的报销流程图发我", NO_IMAGE)],
    [Turn("unknown-filename", "请发《金鱼退休流程.pdf》里的退休流程图", NO_IMAGE)],
    [Turn("ambiguous-filename", "请发《朝阳手册》中的流程图", NO_IMAGE)],
    [Turn("disambiguated-edition", "发我《朝阳手册（行政版）.pdf》里的领用流程图", "行政版", image="office", source="sun-b")],
    [Turn("disambiguated-other-edition", "请发《朝阳手册（人事版）.pdf》里的转岗流程图", "人事版", image="labor", source="sun-a")],
    [Turn("foreign-storage-bucket", "请发《绿蕨借阅手册.pdf》里的借阅流程图", NO_DELIVERY, blocked=True)],
    [Turn("missing-storage-object", "发我《鸢尾领券手册.pdf》里的领券流程图", NO_DELIVERY, blocked=True)],
    [Turn("mcp-source-mismatch", "发我《灰梅入职手册.pdf》里的入职流程图", NO_DELIVERY, blocked=True)],
    [Turn("storage-object-wrong-bytes", "发我《黑松采购手册.pdf》里的采购流程图", "黑松", image="swapped", source="pine")],
    [Turn("correct-text-no-source-attachment", "按《白桦报销制度.pdf》，报销需要提交哪些材料？", "(?=.*收据)(?=.*审批单)", source="white")],
    [Turn("source-file-lookup-only", "只帮我找一下《白桦报销制度.pdf》这个文件是否存在", "白桦", switches=SOURCE_ON)],
    [Turn("text-and-file-default-pdf-images-off", "《青竹交接手册.pdf》说交接回执要保留几天？", "17|十七", file="bamboo", switches=(False, False, True, True), source="bamboo")],
    [Turn("no-filename-new-private-user", "请把上次的截图发给我", NO_SOURCE, "B")],
]
