"""Blind opening judgment followed by independent body review and one bounded repair."""
from __future__ import annotations

import argparse
import copy
import json
import time
import threading
from concurrent.futures import ThreadPoolExecutor

from . import course_editor
from .core.job import job_dir, read_manifest, update_manifest
from .core.utils import is_punct, ms_to_clock, read_json, write_json
from .ip_profiles import profile_from_manifest
from .isolated_agent import IsolatedAgentError, fingerprint, input_bytes, run_task
from .isolated_topics import (AUDIT_JSON, INSTRUCTIONS as PRODUCER_INSTRUCTIONS, enabled,
                              evidence_first_review, five_dimension_review, source_rows)
from .topic_agent import (CANDIDATES_JSON, CLIP_EXCERPT_REVIEW_RULES, LEGACY_MIN_DURATION_S, MIN_DURATION_S,
                          TopicProposalError, source_fingerprint,
                          validate_topic_payload, _normalize_overlap_reason)
from .clip_hooks import HookError, highlight_text, hook_rows, normalize_hook
from .opening_search import INSTRUCTIONS as SEARCH_INSTRUCTIONS, select_hooks
from .post_review_dedup import finalize as finalize_overlaps, validate_audit as validate_overlap_audit
from .topic_rounds import current_round, require_current_round

REPORT_JSON = "topic-review-report.json"
REVIEW_RULES_VERSION = 4
# Reports created before excerpt-aware review keep their recorded rule identity.
LEGACY_RULES_FINGERPRINTS = {
    "standard": "34d359ac817dc5052365124b0aa76909d156c3973a464e52dec07dc2a5854477",
    "bodyPayoff": "5e129cd39e3afd0180c7d35f76fcdecebb3c7c9cb8f323fce8c48c0dbf30a51c",
    "bodyFirst": "b1d52d6554933f37b89e63dcf15ccef1d8e394b405bf6830226dff28e4192073",
    "fiveDimension": "dc629064e2ead4a5f837622f75cb63f30a84baac27a46a0f314ffd8a9e3b5f11",
}
VERSION_TWO_RULES_FINGERPRINTS = {
    "standard": "714863164874fde60718136629443722643d37142dda6e11e12f749a527acd5d",
    "bodyPayoff": "644ce1a6929ea451a6bf1a4ab82fc0b09947c8b4d156b30f585c983985fd9077",
    "bodyFirst": "c92ab8b5c9b12812e951ff39731b7778f544910c73dfe1660c8b5991f6a40bbe",
    "fiveDimension": "720a2c5445cb36ef38f3ac8b00e3910031705e563b163d0a20735902655e65e8",
}
VERSION_THREE_RULES_FINGERPRINTS = {
    **VERSION_TWO_RULES_FINGERPRINTS,
    "fiveDimension": "5e5564ac0eda14dce196b58ee64c2f97a6844daef206543f90176c252e102648",
}
INTERACTIONS = ("comments", "saves", "shares", "follows")
CORE_DIMENSIONS = ("audience", "opening", "sustained", "payoff", "accountFit")
DIMENSIONS = ("audience", "opening", "sustained", "payoff", *INTERACTIONS, "accountFit", "commercialValue")
LEVELS = {"strong", "medium", "weak", "unknown"}
PASS_LEVELS = {"strong", "medium"}
MIN_STRONG_DIMENSIONS = 2
OPENING_INSTRUCTIONS = """你只审核观众最初会听到的真实开头，不能看到后文，也不能猜后文能兑现什么。
场景是已拍摄的直播切片，只能使用原开头或片内<=5秒原话高光，不允许改稿或补录。
相关目标观众在第一两句话中感到有关、好奇、有反差、情绪或用途之一，即可有继续理由；
不要求吸引所有人，不要求每句话都精彩，不要求五秒内交代完整结论。
分级按切片入口判断：能指出某类相关观众正在等待的具体比较、解释、后果或做法，即可为medium。
人物/产品名称尚未介绍、使用代词、方法尚未揭晓，均不能单独作为weak或unknown的理由；
只有缺失信息让问题或悬念本身都不可辨认，才构成指代缺陷。不得因大多数陌生人不懂专业对象而否定目标人群。
若reason已指出相关人群和具体继续理由，应据此判断medium或strong；判weak须说明该理由为何仍不足，
不能只重复“没说卖什么/没有具体名称/还没讲结论”。纯寒暄、纯代词且没有可辨认的问题或张力仍是weak。
openingObservation表示观察窗口，不是成片剪断位置。窗口末尾落在句中不能据此断言视频剪断、
内容不完整或需要扩长高光；只判断已经听见的入口有无吸引力。短高光之后会接回正文。
判断具体谁会停下、他们以为什么问题即将被回答、为什么愿意继续。冲突句式本身不等于吸引力。
无标题、封面、声音或画面信息时，只判断提供的口播入口，不猜整体点击率和播放量。
返回JSON：{"level":"strong|medium|weak|unknown","reason":"具体说明谁会看或划走及原因",
"perceivedTopic":"观众以为要讲什么","expectedValue":"观众期待得到什么",
"evidence":[{"index":提供的U编号,"quote":"开头原文中的连续引语"}]}。
strong表示人群关系和继续理由都直接显露；medium表示特定相关人群有清楚的继续理由；
weak表示看不出与自己有关或继续的回报；unknown表示提供的开头不足以判断。不要发明上下文。"""
INSTRUCTIONS = """你是没有参加选题的独立审核者。材料只有实际原话、账号和待播放开头，没有选题者自评。
这是已经拍完的直播切片，不能改稿、补录或添加过渡口播。正文须为连续原文；允许把正文内部
不超过5秒的原话高光前置后接回正文，这与连续正文要求兼容。开头较弱只建议片内换高光，
不要为修开头把完整正文缩成不足40秒；只有正文确实不完整、跑题或省略关键条件才建议调边界。
先仅依据opening判断谁会停下、为何继续；后文精彩不能反过来证明开头有效。再检查body能否独立讲清
一个意思，以及context是否显示被省略的关键条件、否定或转折。完整故事、独立分点和相邻分点组合
都可能完整，保留整套方法的介绍和其中一部分时，按当前分点的理解与观看价值判断。判断内容侧传播潜力，
不预测播放量，不把争议自动当成有价值，也不要求同时具备评论/收藏/转发。不要核验观点客观真伪。
openingAssessment 是另一个只看开头的会话已经作出的判断，必须原样保留在opening维度，不能用后文抬高。
分别判断评论(表态/经历)、收藏(将来使用)、转发(帮助他人/表达自己)、关注(期待持续供给)，不能合成分享总分，
也不要求每项都强。commercialValue只分析潜在客户、能力展示和后续承接；产品目标未知要明确未知，不猜收入。
只返回JSON：{"complete":true/false,"faithful":true/false,"needsHuman":true/false,
"completenessReason":"独立说明当前范围怎样讲清对象、展开和收束，省略内容是否改变原意",
"summary":"简短理由","evidence":[{"index":全局U编号,"quote":"原文连续引语"}],
"dimensions":{"audience":{"level":"strong|medium|weak|unknown","reason":"具体受众和为什么关心",
"evidence":[{"index":U编号,"quote":"原文"}]},"opening":同样结构,"sustained":同样结构,
"payoff":同样结构,"comments":同样结构,"saves":同样结构,"shares":同样结构,
"follows":同样结构,"accountFit":同样结构,"commercialValue":同样结构},
"repairable":true/false,"repairInstruction":"若现有原文中调整边界或高光能修复，写明确动作"}。
每个非unknown维度至少给一处body原文证据；unknown必须解释缺什么，不猜测。不得给总分。
没有足够上下文判断原意或关键指代时needsHuman=true。无法仅靠现有连续原话修复就repairable=false。
不要修改、重写或补造原话。
""" + CLIP_EXCERPT_REVIEW_RULES
RULES_FP = fingerprint({"instructions": INSTRUCTIONS, "openingInstructions": OPENING_INSTRUCTIONS,
                        "openingSearch": SEARCH_INSTRUCTIONS, "gate": "source-only-story-first-v3"})
BODY_PAYOFF_INSTRUCTIONS = """
观看收获（payoff）单独根据当前正文判断。先在 reason 里用一句话写清观众实际能带走什么，
再在 evidence 中引用使这句话成立的正文原话。核对细节是否直接支持该收获，不能用旁边的故事、标题或后续预告补足。
具体观察、有辨识度且讲清的观点、故事、亲身经历、解释或办法均可成立。与观点有关的案例、实际行动、结果、
对照、适用对象或理由都能支撑展开。只要一个较小观点已经讲清，就按这个观点评价，不强求教程或大结论。
若主要内容只有空泛承诺、重复笼统断言，或具体细节和主张的关系没有讲清，指出缺了什么再判断收获等级。
课程预告、部分步骤或具体选择信息按已经讲出的内容评估，完整学习可由课程承接。
标题是否忠实另作判断，标题的问题不能当作正文收获不足的证据。仅因这项取证要求，不建议改写或重切正文。
"""
BODY_PAYOFF_RULES_FP = fingerprint({"baseRules": RULES_FP, "bodyPayoffInstructions": BODY_PAYOFF_INSTRUCTIONS})
BODY_FIRST_INSTRUCTIONS = """你是直播切片的独立正文审核员，判断当前正文是否值得进入候选池。
标题、高光、账号与选题者的评价不参与判断。只用正文判断收获；前后文只用于核对指代、条件和原意。
正文能独立讲清一个意思且没有因截取改变原意，并有明确收获，就保留。具体观察、讲清的观点、故事、
亲身经历、解释或办法都可以成立。案例、实际行动、结果、对照、适用对象或理由均可支撑收获。
较小但已经讲清的观点也算，不强求教程或大结论。只有提问、预告、泛泛断言，或细节与观点没有可辨认的关联，
且没有独立讲清的较小内容时，收获不足。具体课程选择信息也可形成收获，课程承接和销售引导可以保留。
节奏慢、口语重复、直播互动或入口弱，不能单独决定去留。
只有断点、指代或跳转妨碍理解或改变原意，才判不完整或不忠实。不要核查事实、改稿、补录或重切正文。
只输出JSON：{"complete":true或false,"faithful":true或false,"hasPayoff":true或false,
"takeaway":"一句话说明观众能带走什么；若没有，写明实际说了什么",
"reason":"说明判定依据或缺失的关键内容","evidence":[{"index":正文U编号,"quote":"正文连续原话"}]}。
""" + CLIP_EXCERPT_REVIEW_RULES
BODY_FIRST_RULES_FP = fingerprint({"baseRules": RULES_FP, "bodyFirstInstructions": BODY_FIRST_INSTRUCTIONS,
                                    "packaging": "locked-body-v1"})
MONTHLY_INSTRUCTIONS = """这是菲一老师已经录完的一条完整月运。仅做整片内容核对。
核对日主、月份、分点和片尾是否连贯，有无截断或改变原意。只要有可辨认的月运讲解就有收获。
开场问候、各分点、结尾和原有节奏都保留。禁止按切片时长、吸引力、开头或传播潜力淘汰、排名或重切。
只输出 JSON，形如 {"complete":true,"faithful":true,"hasPayoff":true,"takeaway":"当月讲解",
"reason":"判断依据","evidence":[{"index":正文U编号,"quote":"正文连续原话"}]}，布尔值据实填写。"""
FIVE_DIMENSION_INSTRUCTIONS = """你是直播/课程短视频切片的独立正文审核员。你的任务是逐条判断锁定正文是否值得进入待选池，按内容证据审核，不凑数、不设通过或淘汰比例。你没有参加选题，不采纳选题者自评，也不参与本轮最终验收。

【输入与证据范围】
输入应包含：候选标识、带全局U编号的锁定正文、必要前后文、拟发布账号及其定位。正文是已经拍摄的连续原话，不能改稿、补录、补造过渡或修改边界。前后文只用于核对指代、条件、转折和原意，不能为正文补出观看收获。标题、封面、讲者名望、选题者评价和预期销量不能替正文证明价值。
目标观众默认是未关注作者、未决定买课、但与此话题有关的短视频用户。不要默认他们已信任讲者、想听完整课程介绍、愿意等到付费后获得价值。也不要要求内容吸引所有陌生人或面向大众。

【锁定的放行条件，不得改动】
complete=true、faithful=true，且 audience、opening、sustained、payoff、accountFit 五项全部达到 medium 或 strong，其中至少2项为 strong，decision 才是 pass；其他情况 decision=reject。五项全为 medium 或只有1项 strong 均淘汰。两项 strong 可以来自五项中的任意两项，但不能抵消其他项的 weak 或 unknown。unknown 不能放行。五项不相互补偿，不打总分。weak 是正常且必要的判断，须指出具体不足；不能因为找得到一句相关原文就抬为 medium，也不能为凑够两项 strong 而抬高评级。

【完整与忠实】
按当前片段已经承担的具体意思或分点判断完整性。现场/课程切片可以先介绍四步只讲其中一步，也可以保留课程预告、购买引导和后续学习承接。不因整套方法没讲完、没有教程、没有宏大结论、尾部开始新话题而机械判不完整。
当前分点理解所需的关键指代、背景、条件、否定、转折或必要解释被截断，确实造成不明、误解或改变原意时，才判相应不完整或不忠实。指出缺失怎样影响当前意思，不能只说“缺后文”。尾部新话题只有在其截断妨碍当前片段理解或歪曲当前意思时才构成问题。不要把内容平淡或收获不足写成不完整。
有足够材料支持当前意思且无截取歪曲迹象时可判 true，不要求核验学科观点、经历或宣传事实的客观真伪。若确实缺少核对关键原意所必需的上下文，应在 reason 明示缺失及不确定之处，不能编造其内容，也不能把该不确定性包装成已发现歪曲；未能确认满足放行条件则不放行。

【五项评级】
通用含义：strong=正文证据直接、有力地支撑该维度，对相关陌生观众的价值关系清楚；medium=正文证据明确且足够，该维度的最低观看理由确实成立；weak=可见材料不足以成立，须说清从证据到结论缺了哪一环；unknown=缺少必要输入，须说明具体缺什么。strong 不要求固定数量的案例、技巧或证据。medium 不是“沾边即可”，weak 不是播放量预测。

audience 受众：说明具体谁在什么情境下为什么关心这段已讲出的内容。medium 要有正文支持的具体处境、兴趣、疑问或选择任务与实际内容的联系；strong 是这种联系直接而鲜明。仅把“成长人群/想变好的人/课程潜在用户”当受众，或从广告性质推断人人想了解价格，不够。具体专业受众、小众兴趣和情绪处境都允许；人群规模不是门槛。不要用“已信任老师、已想报名”填补缺口。

opening 正文入口潜力：只判断正文是否存在使上述相关陌生观众产生关联、好奇、情绪或期待的可引用原话。medium 要说清那段原话让谁期待继续听到什么，以及为什么与他们有关；strong 是关系和继续理由直接显露。仅有“下面很重要”“课程会教你”“我有很多经验”、普通转场或有疑问句式，不自动成立。专业对象未介绍、代词出现、结论尚未揭晓不单独构成 weak；只有问题或张力本身无法辨认才构成缺陷。本项不是实际前五秒评级，不要求此时选高光、证明它恰好不超过五秒或用原五秒决定正文去留。

sustained 持续观看：说明正文如何继续回答、发展或兑现上述兴趣。medium 要有与观众关心点相关的实际新增内容，例如解释让人更明白、对照使差异可判断、故事的行动/后果推进、具体观察深化一个小观点、经验中的反应或情绪变化；strong 是推进清楚且有力。必须说出“从什么推进到什么，新增了什么，为什么观众仍有理由继续”。按时间、章节、权益或履历罗列只是形式，不能凭“先A再B最后C”判 medium。重复宣称好、有经验、会教你，即使顺序清楚也不自动形成推进。允许口语重复、节奏慢或直播互动；只在这些导致缺少足够的实质推进时判 weak，不要求每句话都有新知识。

payoff 观看收获：用一句话说清正文看完已经交付什么，再引原话验证。medium 可以是较小但讲清的观点、具体观察、经历、故事、情绪理解、部分步骤或课程选择信息；不强求教程、操作建议或大结论。strong 是收获的意义与支撑直接而有力。不得把“知道讲者有经验/课程多少钱/有多少权益/品牌有某功能”自动当作足够收获：要进一步说明这些已讲出的信息具体帮助谁澄清什么、判断什么、体验到什么，以及正文怎样支持这种用途。不能把一句评价换成更漂亮的总结，不能把“以后会教你”写成已学会。
课程广告可通过：正文确实给出具体的购买判断信息、与需求有关的差异、可理解的依据、问题解释或体验，使未决定购买的人已获得一项具体价值；并且其他四项也达标。价格、权益、履历、功能可以是这种价值的组成部分，但名词具体或数字精确本身不够。若一段价格/权益信息已足以让特定处境的人判断预算、适用性或选择差异，不得因它是广告而拒绝；不能额外要求展示完整课程、竞争产品、学术证据或实际销量。
若内容只剩笼统承诺、权威自述、促销催促，或列出细节却没让其对目标观众的意义成立，payoff=weak，明确缺失的价值连接。讲者声称的资历可以被如实描述为声称；不因审核不核真伪就把声称当成已展示的能力证明。

accountFit 账号匹配：依据给定账号定位，说明正文的具体主题、表达或受众怎样匹配。medium 要有明确足够的对应；strong 是对应直接有力。不能仅凭素材来自该讲者、属于商业广告、账号可卖课或“都是成长内容”判达标。账号匹配不替代观看价值，卖的是本账号产品也不自动匹配。缺少账号定位且无法从输入确定时为 unknown，说明缺失；不能猜账号画像。

【必须做的反证与每条必答】
先提出最有力的淘汰理由，再核对正文能否反驳它。若通过理由仅是复述内容，或者撤掉“相信讲者/已经想买”后便不成立，应回到相应维度降级。也要检查淘汰理由是否只是“广告/没讲完整套/不是教程/原开头弱”等被明确允许的事项；不能据这些理由淘汰。
每条在顶层 reason 中用清楚的文字回答以下问题，沿用现有字段，不增加顶层字段：
1. 受众与情境：具体谁，在什么处境或兴趣下关心什么？
2. 已交付价值：正文已经交付了什么，观众能具体带走什么？若没有，直说实际只说了什么以及缺口。
3. 正文推进：从什么推进到什么，新增内容如何维持观看？若只有罗列或重复，直说。
4. 最强淘汰理由及反证：最有力的反对理由是什么，正文的哪项实质内容能反驳，还是不能反驳？不能用“有相关内容/有细节/有顺序”空泛回应。
同时明确 complete/faithful 的根据、strong 项数、未达标维度与判定；strong 不足2项时必须明确指出。维度 reason 要解释该维度的证据为何足够或不足；同一原话可以支撑多个维度，但须分别解释，不能用同一句空泛理由替代独立判断。不得从别条素材、未来课程或未提供画面借证。

【开头后置流程】
只在正文通过后，由另一独立会话处理实际原五秒。原五秒弱，可在正文内找不超过五秒的连续原话高光，前置后接回锁定正文；找不到就保留原开头，正文仍进入待选。不得反过来用原五秒弱、找不到高光淘汰已通过正文，也不得为修开头缩切正文。本次只给正文五维结论，不写标题、不选高光。

【输出格式】
只返回一个 JSON 对象，保留旧 schema。complete、faithful 为布尔值；decision 只取 pass 或 reject；dimensions 恰为以下五项；各 level 只取 strong、medium、weak、unknown。
{
  "complete": true,
  "faithful": true,
  "takeaway": "一句话写实际已交付收获；无足够收获时如实说明实际内容",
  "reason": "受众与情境：……；已交付价值：……；正文推进：……；最强淘汰理由及反证：……；完整与忠实：……；判定：……",
  "evidence": [{"index": 123, "quote": "正文连续原话"}],
  "dimensions": {
    "audience": {"level": "strong", "reason": "本维度具体根据与证据到结论的联系", "evidence": [{"index": 123, "quote": "正文连续原话"}]},
    "opening": {"level": "medium", "reason": "正文入口潜力的具体根据", "evidence": [{"index": 123, "quote": "正文连续原话"}]},
    "sustained": {"level": "strong", "reason": "具体新增与推进为何足够", "evidence": [{"index": 123, "quote": "正文连续原话"}]},
    "payoff": {"level": "medium", "reason": "实际收获及直接支持关系", "evidence": [{"index": 123, "quote": "正文连续原话"}]},
    "accountFit": {"level": "medium", "reason": "正文证据与给定账号定位的对应", "evidence": [{"index": 123, "quote": "正文连续原话"}]}
  },
  "decision": "pass"
}
上例只说明结构，不预设评级或判定。顶层 evidence 必须有正文证据；每个非 unknown 维度至少引用一处正文连续原话，弱项也引用能显示不足的实际内容并解释缺口。index 必须对应输入的全局U编号，quote 必须是对应正文原话中的连续引语，不能拼接、改字或编造。unknown 的 evidence 可为空，但必须解释缺失。完整性与原意核对可在 reason 中点明前后文编号及影响，不能拿前后文充当维度收获证据。最终复核 decision 与 complete/faithful、五项 level 严格一致。
"""
FIVE_DIMENSION_RULES_FP = fingerprint({"baseRules": BODY_FIRST_RULES_FP,
                                        "instructions": FIVE_DIMENSION_INSTRUCTIONS})
EVIDENCE_FIRST_INSTRUCTIONS = """你独立审核一段已录制的直播或课程切片。只根据提供的带全局U编号的原话、必要前后文及拟发布账号判断。
当前正文需要证明三件事：具体哪类观众在什么情境下会关心；看完实际得到什么并由正文连续原话直接支持；有一个原片可用的切口。
观看收获可以是小而明确的判断、问答、方法、案例、经历、情绪或具体购买选择信息。短问答可以直接兑现，不要求额外铺垫或多次推进。
用前后文查证必要指代、条件、否定、转折和原意，不能用前后文、标题、权威自述或未来课程补足当前正文的收获。
允许整套方法先讲其中一个独立分点，允许有课程承接和直播互动。空泛承诺、无实质推进的反复罗列不能冒充已经交付的内容。
入口可以是 sourceOpening 中的有效原话，也可以是正文中一处可放片头的连续原话短句。后者须来自单个U编号，真实时长不超过5秒，
且起点距正文开始至少5秒。正文有明确收获且存在可用入口时，不因原开头慢而直接拒绝。仍需在给定账号受众和定位内说明其相关性。
不评级受众、开头、持续观看、观看收获或账号匹配，不输出总分、发布标题、高光成品或优先级。

正文语义独立完整且忠实原意、audience明确、hasPayoff=true并有正文引语、entryEvidence可用时，decision=pass；否则拒绝，
但若已有明确观众与正文收获，只因边界不合适，可在提供的邻接原文内返回一次decision=repair，保留同一核心意思、账号和已有正文证据，
修正连续正文起止。时长严格为60～360秒（含两端）。不能补录、改写、拼接或加无关句凑时长。
已经修过时只允许pass或reject。reject如实说明缺少什么，不编造观众或证据。只能返回JSON对象：
{"complete":true,"faithful":true,"audience":"具体观众与处境；无法确认则为空字符串",
"hasPayoff":true,"takeaway":"一句话写实际所得；无收获则说明实际说了什么",
"evidence":[{"index":提供的正文U编号,"quote":"支持所得或显示其不足的连续原话"}],
"entryEvidence":{"index":提供的正文U编号,"quote":"能建立观看理由的连续原话"},
"reason":"具体说明观看理由、证据、切口和结论",
"decision":"pass|reject|repair","repair":null}。
缺少可用入口时entryEvidence为null。decision为repair时，repair为
{"startUtteranceIndex":全局U编号,"endUtteranceIndex":全局U编号,"keywords":["新正文中2至6个原词"],
"openingReason":"为何从这里开始","closingReason":"为何在这里结束","completenessReason":"新正文如何保持完整与原意","reason":"原切口缺什么及为何这样修"}。
每个quote必须逐字来自对应U，至少给一处当前正文evidence，不能只提供改切后才加入的原话。
"""
EVIDENCE_FIRST_RULES_FP = fingerprint({"instructions": EVIDENCE_FIRST_INSTRUCTIONS,
    "openingInstructions": OPENING_INSTRUCTIONS, "openingSearch": SEARCH_INSTRUCTIONS,
    "gate": "source-evidence-and-one-boundary-repair-v1"})


def _rules_fingerprint(policy: dict, *, version: int = REVIEW_RULES_VERSION, audit=None, course_prompt=None) -> str:
    if policy.get("editorVersion") == "v3-fast":
        if audit is not None and audit.get("editorRevision", 1) == 1:
            # First pilot receipts were bound to the original, longer editor prompt.
            return "a9ad5625705b35f509b6227f79da2c96b1c38bc1a522eb574b23236c73c19c99"
        from .fast_topics import EDITOR, LEGACY_EDITOR, CORRECT
        revision = (audit or {}).get("editorRevision", 3)
        if type(revision) is not int or revision not in {2, 3, 4}:
            raise IsolatedAgentError("不支持的主编选题提示词版本")
        prompt = LEGACY_EDITOR if revision == 2 else EDITOR
        if revision == 4:
            from .long_review import PROMPT as review_prompt
            prompt = [prompt, review_prompt]
        if "courseEditor" in policy:
            if course_prompt is None:
                selected_prompt = course_editor.LEGACY_PROMPT if revision == 2 else course_editor.PROMPT
                if policy.get("stagedEditor"):
                    selected_prompt = course_editor.staged_editor.RULES
            else:
                selected_prompt = course_editor.KNOWN_PROMPTS.get(course_prompt)
                if selected_prompt is None:
                    raise IsolatedAgentError("不支持的全课主编提示词版本")
            return fingerprint([prompt, CORRECT, "v3-fast", selected_prompt])
        return fingerprint([prompt, CORRECT, "v3-fast"])
    versions = {1: LEGACY_RULES_FINGERPRINTS, 2: VERSION_TWO_RULES_FINGERPRINTS,
                3: VERSION_THREE_RULES_FINGERPRINTS, REVIEW_RULES_VERSION: {
        "standard": RULES_FP, "bodyPayoff": BODY_PAYOFF_RULES_FP,
        "bodyFirst": BODY_FIRST_RULES_FP, "fiveDimension": FIVE_DIMENSION_RULES_FP}}
    if type(version) is not int or version not in versions:
        raise IsolatedAgentError("不支持的选题审核规则版本")
    if evidence_first_review(policy):
        if version == 3:
            # Original source-evidence reviews predate the v4 five-dimension gate.
            return "d9560b4ccc2eedecf6ab1b556eb856378033786527084892f9973d8be3e958b9"
        if version != REVIEW_RULES_VERSION:
            raise IsolatedAgentError("选题证据审核报告使用了旧规则版本")
        return EVIDENCE_FIRST_RULES_FP
    fingerprints = versions[version]
    if policy.get("wholeSource") and policy.get("feiyiMonthlyReview"):
        return fingerprint({"base": fingerprints["bodyFirst"], "monthly": MONTHLY_INSTRUCTIONS})
    if five_dimension_review(policy):
        return fingerprints["fiveDimension"]
    if policy.get("bodyFirstReview") is True or policy.get("wholeSource") is True:
        return fingerprints["bodyFirst"]
    return fingerprints["bodyPayoff"] if policy.get("bodyPayoffEvidence") is True else fingerprints["standard"]


def _evidence(items, rows: dict, *, required=True):
    if not isinstance(items, list) or (required and not items):
        raise IsolatedAgentError("审核结论缺少原文证据")
    for evidence in items:
        if (not isinstance(evidence, dict) or type(evidence.get("index")) is not int
                or evidence["index"] not in rows or not isinstance(evidence.get("quote"), str)
                or not evidence["quote"].strip()
                or not any(evidence["quote"] in text for text in
                           rows[evidence["index"]].get("texts", [rows[evidence["index"]].get("text", "")]))):
            raise IsolatedAgentError("审核证据不是提供的原文连续引语")


def _evidence_entry(result, candidate, utterances):
    """Validate entry evidence, and return its legal hook when it is deeper in the body."""
    entry = result.get("entryEvidence")
    if entry is None:
        return None
    start, end = candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]
    _evidence([entry], {row["index"]: row for row in source_rows(utterances, start, end)})
    index = entry["index"]
    if any(row["index"] == index and entry["quote"] in row["text"]
           for row in _opening_prefix(utterances, start, end, 5000)):
        return None
    try:
        return normalize_hook({"startUtteranceIndex": index, "endUtteranceIndex": index,
                               "quote": entry["quote"], "reason": "正文审核找到的原话入口"},
                              start, end, utterances)
    except HookError as error:
        raise IsolatedAgentError(f"正文入口没有可用的原话切口：{error}") from None


def _evidence_verdict(result, candidate, utterances):
    start, end = candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]
    if any(type(result.get(key)) is not bool for key in ("complete", "faithful", "hasPayoff")):
        raise IsolatedAgentError("选题证据审核缺少完整性、忠实性或收获结论")
    if (not isinstance(result.get("audience"), str) or "entryEvidence" not in result
            or "repair" not in result or any(not isinstance(result.get(key), str) or not result[key].strip()
                                             for key in ("takeaway", "reason"))):
        raise IsolatedAgentError("选题证据审核缺少受众、收获、切口或理由")
    _evidence(result.get("evidence"), {row["index"]: row for row in source_rows(utterances, start, end)})
    _evidence_entry(result, candidate, utterances)
    decision = result.get("decision")
    has_value = bool(result["audience"].strip()) and result["hasPayoff"]
    passes = has_value and result["complete"] and result["faithful"] and result["entryEvidence"] is not None
    if decision == "repair" and not passes and has_value and isinstance(result["repair"], dict):
        return decision
    if decision != ("pass" if passes else "reject") or result["repair"] is not None:
        raise IsolatedAgentError("选题决定与正文证据或切口修复不一致")
    return decision


def _evidence_repair(result, candidate, utterances, *, batch_id, profile, min_duration_s):
    repair = result["repair"]
    old_start, old_end = candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]
    start, end = repair.get("startUtteranceIndex"), repair.get("endUtteranceIndex")
    first, last = max(0, old_start - 12), min(len(utterances) - 1, old_end + 12)
    if (type(start) is not int or type(end) is not int or not first <= start <= end <= last
            or (start, end) == (old_start, old_end)
            or not any(start <= quote["index"] <= end for quote in result["evidence"])):
        raise IsolatedAgentError("修复必须在邻接原文内调整边界并保留原看点证据")
    text_fields = ("openingReason", "closingReason", "completenessReason", "reason")
    if any(not isinstance(repair.get(key), str) or not repair[key].strip() for key in text_fields):
        raise IsolatedAgentError("改切缺少边界、完整性或修复理由")
    revised = {**candidate, **{key: repair.get(key) for key in (*text_fields[:-1], "keywords")},
               "topicIndex": 1, "startUtteranceIndex": start, "endUtteranceIndex": end,
               "hook": None, "overlapReason": ""}
    fp = source_fingerprint(utterances)
    try:
        checked, = validate_topic_payload({"batchId": batch_id, "sourceFingerprint": fp,
            "proposals": [revised]}, utterances, batch_id=batch_id, fingerprint=fp,
            profile=profile, min_duration_s=min_duration_s)
    except TopicProposalError as error:
        raise IsolatedAgentError(f"建议切口未通过正文校验：{error}") from None
    return {**checked, "topicIndex": candidate["topicIndex"]}


def _boundary_audit(initial, original, revised):
    return {"kind": "body_boundary", "instruction": initial["repair"]["reason"],
            "beforeRange": [original["startUtteranceIndex"], original["endUtteranceIndex"]],
            "afterRange": [revised["startUtteranceIndex"], revised["endUtteranceIndex"]]}


def _minimum_strong_dimensions(version: int) -> int:
    if type(version) is not int or version not in (1, 2, 3, REVIEW_RULES_VERSION):
        raise IsolatedAgentError("不支持的选题审核规则版本")
    return MIN_STRONG_DIMENSIONS if version >= 4 else 0


def _body_verdict(result: dict, body: list, *, five_dimensions: bool,
                  min_strong: int = MIN_STRONG_DIMENSIONS) -> str:
    fields = ("complete", "faithful") if five_dimensions else ("complete", "faithful", "hasPayoff")
    if any(type(result.get(key)) is not bool for key in fields):
        raise IsolatedAgentError("正文审核缺少必填的布尔结论")
    if any(not isinstance(result.get(key), str) or not result[key].strip() for key in ("takeaway", "reason")):
        raise IsolatedAgentError("正文审核缺少收获或理由")
    rows = {row["index"]: row for row in body}
    _evidence(result.get("evidence"), rows)
    passed = all(result[key] for key in fields)
    if five_dimensions:
        dimensions = result.get("dimensions")
        if not isinstance(dimensions, dict):
            raise IsolatedAgentError("正文审核缺少五项评级")
        _validate_dimensions(dimensions, CORE_DIMENSIONS, rows)
        passed = passed and all(dimensions[key]["level"] in PASS_LEVELS for key in CORE_DIMENSIONS)
        passed = passed and sum(dimensions[key]["level"] == "strong" for key in CORE_DIMENSIONS) >= min_strong
    return "pass" if passed else "reject"


def _body_presentation(result: dict, opening: dict, *, five_dimensions: bool) -> dict:
    dimensions = {key: {"level": "unknown", "reason": "本轮仅审核正文是否可独立保留", "evidence": []}
                  for key in DIMENSIONS}
    if five_dimensions:
        dimensions.update({key: result["dimensions"][key] for key in CORE_DIMENSIONS})
    else:
        dimensions["payoff"] = {"level": "medium" if result["hasPayoff"] else "weak",
                                "reason": result["takeaway"], "evidence": result["evidence"]}
    dimensions["opening"] = opening
    return {"complete": result["complete"], "faithful": result["faithful"],
            "needsHuman": False, "repairable": False, "summary": result["reason"],
            "completenessReason": result["reason"], "evidence": result["evidence"], "dimensions": dimensions}


def _validate_dimensions(dimensions: dict, names: tuple, body: dict) -> None:
    if not isinstance(dimensions, dict):
        raise IsolatedAgentError("正文审核缺少各项评级")
    for name in names:
        item = dimensions.get(name)
        if (not isinstance(item, dict) or not isinstance(item.get("level"), str)
                or item["level"] not in LEVELS or not isinstance(item.get("reason"), str)
                or not item["reason"].strip()):
            raise IsolatedAgentError(f"审核维度 {name} 不完整")
        _evidence(item.get("evidence"), body, required=item["level"] != "unknown")


def validate_result(result: dict, material: dict, *, binary=False) -> str:
    for field in ("complete", "faithful", "needsHuman", "repairable"):
        if type(result.get(field)) is not bool:
            raise IsolatedAgentError(f"审核结果缺少布尔字段 {field}")
    if not str(result.get("summary") or "").strip():
        raise IsolatedAgentError("审核缺少结论理由")
    if not str(result.get("completenessReason") or "").strip():
        raise IsolatedAgentError("审核缺少独立的完整性意见")
    body = {row["index"]: row for row in material["body"]}
    available = {**body, **{row["index"]: row for row in material["context"]}}
    _evidence(result.get("evidence"), available)
    dimensions = result.get("dimensions") or {}
    _validate_dimensions(dimensions, DIMENSIONS, body)
    if binary and (result["needsHuman"] or any(
            dimensions[name]["level"] == "unknown" for name in CORE_DIMENSIONS)):
        return "repair" if result["repairable"] and result.get("repairInstruction") else "reject"
    if result["needsHuman"]:
        return "needs_human"
    if any(dimensions[name]["level"] == "unknown" for name in CORE_DIMENSIONS):
        return "needs_human"
    passed = (result["complete"] and result["faithful"]
              and all(dimensions[name]["level"] in PASS_LEVELS for name in CORE_DIMENSIONS))
    if passed:
        return "pass"
    if result["repairable"]:
        if not str(result.get("repairInstruction") or "").strip():
            raise IsolatedAgentError("可修复结论缺少具体修复动作")
        return "repair"
    return "reject"


def validate_opening(result: dict, material: dict) -> None:
    if (result.get("level") not in LEVELS
            or any(not str(result.get(key) or "").strip()
                   for key in ("reason", "perceivedTopic", "expectedValue"))):
        raise IsolatedAgentError("独立开头判断缺少人群、主题或继续观看理由")
    rows = {}
    for row in material["opening"]:
        rows.setdefault(row["index"], {"texts": []})["texts"].append(row["text"])
    _evidence(result.get("evidence"), rows,
              required=result["level"] != "unknown")


def _opening_prefix(utterances: list, start: int, end: int, duration: int) -> list:
        opening = []
        cutoff = utterances[start]["start_time"] + duration
        for row in source_rows(utterances, start, end):
            if row["startTime"] >= cutoff:
                break
            if row["endTime"] <= cutoff:
                opening.append(row)
                continue
            # A long ASR utterance is not equivalent to the first five seconds.
            # Map timed spoken characters to an exact prefix of the source text.
            words = utterances[row["index"]].get("words") or []
            count = sum(sum(not is_punct(c) for c in str(word.get("text") or ""))
                        for word in words if word["end_time"] <= cutoff)
            if count:
                visible, spoken = [], 0
                for char in row["text"]:
                    if not is_punct(char):
                        if spoken >= count:
                            break
                        spoken += 1
                    visible.append(char)
                opening.append({**row, "text": "".join(visible), "endTime": cutoff})
        return opening


def blind_material(candidate: dict, utterances: list) -> dict:
    start, end = candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]
    hook = candidate.get("hook")
    opening = []
    remaining = 5000
    if hook:
        opening = hook_rows(hook, utterances)
        remaining -= opening[-1]["endTime"] - opening[0]["startTime"]
    if remaining > 0:
        opening += _opening_prefix(utterances, start, end, remaining)
    return {"topicIndex": candidate["topicIndex"], "account": candidate["account"],
            **({"title": candidate["publishTitle"], "shortTitle": candidate["shortTitle"]}
               if candidate.get("publishTitle") else {}),
            "opening": opening,
            "openingObservation": {"windowMs": 5000, "playbackContinues": True,
                "windowEndIsNotClipEnd": True, "mode": "highlight_then_body" if hook else "body_opening"},
            "body": source_rows(utterances, start, end),
            "context": source_rows(utterances, max(0, start - 3), start - 1)
                       + source_rows(utterances, end + 1, min(len(utterances) - 1, end + 3))}


def _inputs(batch_id: str):
    manifest = read_manifest(batch_id)
    if not enabled(manifest):
        raise IsolatedAgentError("批次未启用独立选题流程")
    directory = job_dir(batch_id)
    if manifest["isolatedTopics"].get("stagedEditor") and manifest["stage"] in {"transcribed","corrected","sanitized"}:
        raise IsolatedAgentError("尚未完成分轮主编，不能进入标题阶段")
    rows = read_json(directory / "semantic-source.json")["result"]["utterances"]
    payload = read_json(directory / CANDIDATES_JSON)
    audit = read_json(directory / AUDIT_JSON)
    require_current_round(manifest, payload, audit)
    candidates = payload.get("candidates") or []
    if (manifest["isolatedTopics"].get("wholeSource") is True
            and (audit.get("wholeSource") is not True or len(candidates) != 1
                 or candidates[0].get("startUtteranceIndex") != 0
                 or candidates[0].get("endUtteranceIndex") != len(rows) - 1
                 or candidates[0].get("hook") is not None)):
        raise IsolatedAgentError("整条口播审核必须使用唯一的全段候选")
    if (payload.get("sourceFingerprint") != source_fingerprint(rows)
            or audit.get("sourceFingerprint") != payload["sourceFingerprint"]
            or audit.get("candidatesFingerprint") != fingerprint(candidates)
            or not audit.get("generationSessionIds")):
        raise IsolatedAgentError("生成审计、候选或原文指纹不匹配，不能独立审核")
    if manifest["isolatedTopics"].get("longReview") or audit.get("editorRevision") == 4:
        from . import long_review
        long_review.validate(directory, audit, len(rows), len(candidates))
    return manifest, directory, rows, candidates, audit


def load_report(batch_id: str) -> dict:
    manifest, directory, rows, candidates, audit = _inputs(batch_id)
    report = read_json(directory / REPORT_JSON)
    policy = manifest["isolatedTopics"]
    rules_fp = _rules_fingerprint(policy, version=report.get("reviewRulesVersion", 1), audit=audit,
                                 course_prompt=report.get("courseEditorPrompt"))
    five_dimensions = five_dimension_review(policy)
    evidence_first = evidence_first_review(policy)
    profile = profile_from_manifest(manifest) if evidence_first else None
    body_first = policy.get("wholeSource") is True or policy.get("bodyFirstReview") is True
    require_current_round(manifest, report)
    if (report.get("sourceFingerprint") != source_fingerprint(rows)
            or report.get("candidatesFingerprint") != fingerprint(candidates)
            or report.get("generationAuditFingerprint") != fingerprint(audit)
            or report.get("rulesFingerprint") != rules_fp
            or report.get("approvedFingerprint") != fingerprint(report.get("approvedCandidates"))
            or len(report.get("items") or []) != len(candidates)):
        raise IsolatedAgentError("审核报告过期或缺项，不能进入标题与生产")
    by_index = {item["topicIndex"]: item for item in candidates}
    decisions = report["items"]
    if ({item.get("topicIndex") for item in decisions} != set(by_index)
            or len(decisions) != len(by_index)):
        raise IsolatedAgentError("审核报告的选题编号缺失或重复")
    validate_overlap_audit(report, rows)
    sessions = set(audit["generationSessionIds"])
    course, verdicts = course_editor.selected(manifest, audit, candidates)
    if report.get("courseEditor") != course:
        raise IsolatedAgentError("审核报告与全课主编终选收据不符")
    if course:
        sessions.add(course["sessionId"])
        sessions.update(course.get("sessionIds", []))
    passed = []
    for item in decisions:
        ids = item.get("sessionIds") or []
        # Rejections share one verified course session and have no title sessions.
        rejected = course and not verdicts[item["topicIndex"]]["keep"]
        if (not ids and not rejected) or any(not isinstance(s, str) or not s or s in sessions for s in ids):
            raise IsolatedAgentError("审核收据存在会话复用")
        if len(ids) != len(set(ids)):
            raise IsolatedAgentError("审核与修复复用了会话")
        sessions.update(ids)
        effective = item.get("effectiveCandidate") or {}
        if effective.get("topicIndex") != item["topicIndex"]:
            raise IsolatedAgentError("审核结论与实际候选编号不一致")
        if effective.get("hook"):
            try:
                checked_hook = normalize_hook(effective["hook"], effective["startUtteranceIndex"],
                                              effective["endUtteranceIndex"], rows)
            except HookError as error:
                raise IsolatedAgentError(str(error)) from None
            if checked_hook != effective["hook"]:
                raise IsolatedAgentError("审核高光与原文字词时间轴不一致")
        for search in item.get("openingSearches") or []:
            if (search.get("bodyPreserved") is not True or search.get("bodyRange") !=
                    [effective["startUtteranceIndex"], effective["endUtteranceIndex"]]):
                raise IsolatedAgentError("高光重选改变了锁定的正文范围")
        if policy.get("editorVersion") == "v3-fast":
            from .fast_topics import validate_editor_item
            validate_editor_item(item, by_index[item["topicIndex"]], audit, rows, verdicts if course else None)
            if item["decision"] == "pass":
                passed.append(effective)
            continue
        material = blind_material(effective, rows)
        validate_opening(item.get("openingAssessment") or {}, material)
        result = item.get("review") or {}
        if (result.get("dimensions") or {}).get("opening") != item["openingAssessment"]:
            raise IsolatedAgentError("全文审核改写了只看开头时的判断")
        if body_first:
            original = by_index[item["topicIndex"]]
            body_review = item.get("bodyReview") or {}
            if evidence_first:
                expected_body = original
                before = item.get("initialBodyReview")
                repairs = [step for step in item.get("repairHistory", [])
                           if step.get("kind") == "body_boundary"]
                if before is not None:
                    if _evidence_verdict(before, original, rows) != "repair":
                        raise IsolatedAgentError("改切缺少初审决定")
                    expected_body = _evidence_repair(before, original, rows, batch_id=batch_id,
                        profile=profile, min_duration_s=audit.get("minDurationSeconds", MIN_DURATION_S))
                    if repairs != [_boundary_audit(before, original, expected_body)]:
                        raise IsolatedAgentError("改切范围与审核记录不一致")
                elif repairs:
                    raise IsolatedAgentError("改切缺少初审证据")
                if any(effective.get(key) != value for key, value in expected_body.items()
                       if key not in {"hook", "overlapReason"}):
                    raise IsolatedAgentError("最终正文不是原候选或已审计的改切")
                verdict = _evidence_verdict(body_review, expected_body, rows)
                if verdict == "repair":
                    raise IsolatedAgentError("最终正文仍待改切，不能进入制作")
            else:
                if any(effective.get(key) != original.get(key) for key in (
                        "startUtteranceIndex", "endUtteranceIndex", "account")):
                    raise IsolatedAgentError("正文优先审核不得改变正文范围或账号")
                verdict = _body_verdict(body_review, material["body"], five_dimensions=five_dimensions,
                                        min_strong=_minimum_strong_dimensions(report.get("reviewRulesVersion", 1)))
            if result != _body_presentation(body_review, item["openingAssessment"],
                                            five_dimensions=five_dimensions):
                raise IsolatedAgentError("展示结论与正文审核不一致")
            if "titleFailure" in item:
                failure = item["titleFailure"]
                if (verdict != "pass" or item.get("deduplication") or not isinstance(failure, dict)
                        or not isinstance(failure.get("reason"), str) or not failure["reason"].strip()
                        or not isinstance(failure.get("sessionIds"), list)
                        or len(failure["sessionIds"]) != 2
                        or failure["sessionIds"][0] == failure["sessionIds"][1]
                        or any(session not in ids for session in failure["sessionIds"])):
                    raise IsolatedAgentError("标题待处理缺少可核验的失败收据")
                verdict = "needs_human"
            elif verdict == "pass" and not item.get("deduplication"):
                title = effective.get("titleAudit") or {}
                if (not effective.get("publishTitle") or title.get("title") != effective["publishTitle"]
                        or not effective.get("shortTitle") or title.get("shortTitle") != effective["shortTitle"]
                        or effective.get("titleSessionId") not in ids):
                    raise IsolatedAgentError("缺少已审核的标题或标题会话")
        else:
            verdict = validate_result(result, material, binary=report.get("binaryDecisions", False))
        expected = ("reject" if report.get("binaryDecisions") else "needs_human") if verdict == "repair" else verdict
        if item.get("deduplication"):
            if verdict != "pass":
                raise IsolatedAgentError("去重淘汰应保留原有内容审核通过结论")
            expected = "reject"
        if item.get("decision") != expected:
            raise IsolatedAgentError("审核决定不符合已记录的证据与规则")
        if expected == "pass":
            passed.append(effective)
    if fingerprint(passed) != report["approvedFingerprint"]:
        raise IsolatedAgentError("审核通过集合与逐条决定不一致")
    return report


def locked_highlight(candidate: dict, utterances: list) -> str:
    from .topics_local import NO_HIGHLIGHT_MARKER
    hook = candidate.get("hook")
    if not hook:
        return NO_HIGHLIGHT_MARKER
    return highlight_text(hook, utterances)


def controller_selection(batch_id: str, report: dict) -> dict | None:
    path = job_dir(batch_id) / "topic-controller-selection.json"
    if not path.exists():
        return None
    decision = read_json(path)
    # Keep the independent review as evidence. This decision only admits a
    # previously published, single rejected candidate to the teacher's queue.
    items = report["items"]
    if (decision.get("batchId") != batch_id
            or decision.get("reportFingerprint") != fingerprint(report)
            or decision.get("status") != "待选"
            or not isinstance(decision.get("recordId"), str) or not decision["recordId"]
            or len(items) != 1 or items[0]["decision"] != "reject"
            or decision.get("topicIndex") != items[0]["topicIndex"]
            or report["approvedCandidates"]):
        raise IsolatedAgentError("总控待选决定与原审核不一致")
    return decision


def production_candidates(batch_id: str, report: dict) -> list:
    if controller_selection(batch_id, report):
        return [report["items"][0]["effectiveCandidate"]]
    return report["approvedCandidates"]


def eligible_topic_indexes(batch_id: str | None, report: dict) -> set[int]:
    indexes = {item["topicIndex"] for item in report["items"] if item["decision"] == "pass"}
    decision = controller_selection(batch_id, report) if batch_id else None
    if decision:
        indexes.add(decision["topicIndex"])
    return indexes


def require_plan_review(batch_id: str) -> None:
    from .review_presentation import ROW_FIELDS, presentation
    from .publish_text_policy import apply_approved_content_display_corrections
    from .isolated_topics import human_review_required
    manifest = read_manifest(batch_id)
    expected_status = "待选" if human_review_required(manifest) else "选中"
    report = load_report(batch_id)
    controller_admitted = controller_selection(batch_id, report)
    if controller_admitted:
        expected_status = "待选"
    directory = job_dir(batch_id)
    approved = {item["topicIndex"]: item for item in production_candidates(batch_id, report)}
    decisions = {item["topicIndex"]: item for item in report["items"]}
    plan = read_json(directory / "semantic-plan.json")
    rows = read_json(directory / "feishu-rows.json")["rows"]
    utterances = read_json(directory / "semantic-source.json")["result"]["utterances"]
    from .v3_display import resolve, render
    display_context = (resolve(batch_id, utterances)
                       if manifest.get("orchestration", {}).get("workflowVersion") == "v3-fast" else {})
    approved_display_corrections = (manifest.get("publicationDisplayCorrections") or {}).get(
        "changes", [])
    lexicon_path = directory / "correction-audit-lexicon.json"
    if lexicon_path.exists():
        lexicon = read_json(lexicon_path)
        allowed_display_mappings = {
            item["recognizedTerm"]: item["correctedTerm"]
            for item in lexicon.get("knownCorrections", [])
        }
    else:
        allowed_display_mappings = {}
    if (not approved or len(plan) != len(approved) or len(rows) != len(approved)
            or {item["index"] for item in plan} != set(approved)
            or {item["index"] for item in rows} != set(approved)):
        raise IsolatedAgentError("生产集合不等于独立审核通过集合")
    for item in plan:
        candidate = approved[item["index"]]
        if any(item.get(key) != candidate.get(key) for key in (
                "startUtteranceIndex", "endUtteranceIndex", "hook", "account")):
            raise IsolatedAgentError("审核后切片、账号或播放开头发生变化，不能使用旧审核")
    for row in rows:
        candidate = approved[row["index"]]
        expected_body = "\n".join(
            f"[{ms_to_clock(u['start_time'], with_ms=False)}] {u['text']}"
            for u in utterances[candidate["startUtteranceIndex"]:candidate["endUtteranceIndex"] + 1])
        display_body = expected_body
        if approved_display_corrections:
            display_body, _ = apply_approved_content_display_corrections(
                expected_body, approved_display_corrections, allowed_display_mappings,
                index=row["index"])
        already_selected = (controller_admitted and row.get("status") == "选中"
                            and row.get("recordId") == controller_admitted["recordId"])
        highlight = locked_highlight(candidate, utterances)
        allowed = {(expected_body, highlight), (display_body, highlight),
                   (render(display_body, display_context), render(highlight, display_context))}
        if ((row.get("status") != expected_status and not already_selected)
                or (row.get("content"), row.get("highlightContent")) not in allowed):
            raise IsolatedAgentError("飞书待推送内容或开头与审核版本不一致")
        display = presentation(decisions[row["index"]], report, utterances)
        if any(row.get(key) != display[key] for key in ROW_FIELDS):
            raise IsolatedAgentError("飞书待推送审核意见与报告版本不一致")


def run(batch_id: str, *, execute=run_task, prepare_candidate=None, binary=False, workers=1) -> dict:
    if workers not in (1, 2):
        raise IsolatedAgentError("审核并发只允许1或2")
    manifest, directory, utterances, candidates, audit = _inputs(batch_id)
    policy = manifest.get("isolatedTopics") or {}
    whole_source = policy.get("wholeSource") is True
    fast = policy.get("editorVersion") == "v3-fast"
    if fast:
        workers = 3
    body_first = whole_source or policy.get("bodyFirstReview") is True
    five_dimensions = five_dimension_review(policy)
    evidence_first = evidence_first_review(policy)
    binary = body_first or binary or policy.get("binaryDecisions", False)
    body_payoff_evidence = policy.get("bodyPayoffEvidence") is True
    # Older generation audits predate the duration snapshot and used 40 seconds.
    min_duration_s = audit.get("minDurationSeconds", MIN_DURATION_S if evidence_first else LEGACY_MIN_DURATION_S)
    full_instructions = INSTRUCTIONS.replace(f"{LEGACY_MIN_DURATION_S:g}秒", f"{min_duration_s:g}秒")
    full_instructions += BODY_PAYOFF_INSTRUCTIONS if body_payoff_evidence else ""
    search_enabled = not whole_source and policy.get("openingSearch", False)
    budget = int(policy.get("requestBytes", 24000))
    if execute is run_task:
        def execute(folder, task_id, prompt, material):
            from .title_method import request_budget
            task_budget = request_budget(material, budget)
            try:
                return run_task(folder, task_id, prompt, material, max_input_bytes=task_budget)
            except IsolatedAgentError as error:
                if not body_first or "JSONDecodeError" not in str(error):
                    raise
                return run_task(folder, task_id + "-format2", prompt + "\n只返回一个有效的JSON对象。",
                                material, max_input_bytes=task_budget)
    if manifest.get("stage") != "topic_candidates":
        raise IsolatedAgentError("独立审核要求 stage=topic_candidates")
    producer_sessions = set(audit["generationSessionIds"])
    used_sessions = set(producer_sessions)
    decisions, approved = [], []
    profile = profile_from_manifest(manifest)
    session_lock = threading.Lock()

    active_round = current_round(manifest)

    def call(task_id, instructions, material):
        if active_round["number"] > 1:
            task_id = f"{task_id}-r{active_round['number']:04d}"
        receipt = execute(directory, task_id, instructions, material)
        with session_lock:
            if not receipt.get("sessionId") or receipt["sessionId"] in used_sessions:
                raise IsolatedAgentError("生成者与审核者或不同任务复用了会话，拒绝自审")
            used_sessions.add(receipt["sessionId"])
        return receipt

    def judge_opening(candidate, *, task_id):
        material = blind_material(candidate, utterances)
        fields = ("topicIndex", "account", "opening", "openingObservation")
        if not body_first:
            fields += ("title", "shortTitle")
        opening_input = {key: material[key] for key in fields if key in material}
        opening = call(task_id, OPENING_INSTRUCTIONS, opening_input)
        sessions = [opening["sessionId"]]
        try:
            validate_opening(opening["result"], opening_input)
        except IsolatedAgentError as error:
            if not binary:
                raise
            opening = call(task_id + "-schema2", OPENING_INSTRUCTIONS +
                "\n上次结果不符合JSON字段或原文证据要求；修正具体错误，不能看到后文或猜测。",
                {**opening_input, "previousResult": opening["result"], "validationError": str(error)})
            sessions.append(opening["sessionId"])
            validate_opening(opening["result"], opening_input)
        return opening, sessions

    def assess(candidate, *, prefix="", frozen_opening=None):
        material = blind_material(candidate, utterances)
        if frozen_opening is None:
            opening, sessions = judge_opening(candidate, task_id=f"{prefix}open-{candidate['topicIndex']:04d}")
        else:
            opening, sessions = frozen_opening, []
        material["openingAssessment"] = opening["result"]
        prompt = full_instructions + ("\n本轮最终只作要/不要。普通质量问题不要交给人工；无法证实独立完整或忠实即拒绝，能在现有原话修复则给一次具体修复动作。标题和短标题也是待审方案，必须忠实匹配实际正文，不得夸大或许诺正文未兑现的收获。" if binary else "")
        full = call(f"{prefix}review-{candidate['topicIndex']:04d}", prompt, material)
        sessions.append(full["sessionId"])
        def normalize(receipt):
            result = copy.deepcopy(receipt["result"])
            if not isinstance(result.get("dimensions"), dict):
                raise IsolatedAgentError("全文审核缺少各维度意见")
            result["dimensions"]["opening"] = opening["result"]
            if opening["result"]["level"] in {"weak", "unknown"}:
                for name in INTERACTIONS:
                    result["dimensions"][name] = {"level": "unknown",
                        "reason": "当前开头尚未提供继续理由，后文互动效果不作正向预测", "evidence": []}
            validate_result(result, material, binary=binary)
            return result
        try:
            result = normalize(full)
        except IsolatedAgentError as error:
            if not binary:
                raise
            full = call(f"{prefix}review-{candidate['topicIndex']:04d}-schema2", prompt +
                "\n上次结果字段或证据不合规。本次仅纠正明确错误，所有引语必须是对应U编号的连续原话。",
                {**material, "previousResult": full["result"], "validationError": str(error)})
            sessions.append(full["sessionId"])
            result = normalize(full)
        return material, result, opening["result"], sessions

    def body_is_sound(result):
        return (result["complete"] and result["faithful"] and not result["needsHuman"]
                and all(result["dimensions"][key]["level"] in {"medium", "strong"}
                        for key in ("audience", "sustained", "payoff", "accountFit")))

    def search_opening(candidate, result, opening, *, prefix, takeaway=None, preferred_hook=None):
        hooks, search_audit, sessions = select_hooks(candidate, utterances, call, prefix=prefix,
                                                       budget=budget, takeaway=takeaway)
        if preferred_hook:
            # Include the evidence-backed opening in the same bounded playback comparison.
            key = lambda hook: (hook["startUtteranceIndex"], hook["endUtteranceIndex"], hook.get("quote"))
            hooks = [preferred_hook, *(hook for hook in hooks if key(hook) != key(preferred_hook))][:3]
        variants = ([None] if candidate.get("hook") else []) + hooks
        best, best_opening, best_receipt = candidate, opening, None
        rank = {"unknown": 0, "weak": 1, "medium": 2, "strong": 3}
        evaluations = []
        for number, hook in enumerate(variants, 1):
            variant = {**candidate, "hook": hook}
            receipt, ids = judge_opening(variant,
                task_id=f"{prefix}option-{candidate['topicIndex']:04d}-{number:02d}")
            sessions += ids
            evaluations.append({"hook": hook, "assessment": receipt["result"], "sessionIds": ids})
            level = receipt["result"]["level"]
            if rank[level] > rank[best_opening["level"]] and (not body_first or level in PASS_LEVELS):
                best, best_opening, best_receipt = variant, receipt["result"], receipt
        search_audit.update(originalHook=candidate.get("hook"), selectedHook=best.get("hook"),
                            evaluations=evaluations, bodyPreserved=True)
        if best_receipt is not None and not body_first:
            _, result, best_opening, ids = assess(best, prefix=prefix + "chosen-", frozen_opening=best_receipt)
            sessions += ids
        return best, result, best_opening, sessions, search_audit

    def evaluate_evidence_body(candidate):
        index = candidate["topicIndex"]
        candidate = {**candidate, "hook": None}

        def assess_evidence(current, *, allow_repair):
            material = blind_material(current, utterances)
            start, end = current["startUtteranceIndex"], current["endUtteranceIndex"]
            body_input = {"body": material["body"], "sourceOpening": material["opening"],
                "account": material["account"],
                "accountPositioning": {
                    account: {"accountName": account, "fixedTopicTags": profile["fixedTagsByAccount"].get(account, [])}
                    for account in material["account"]},
                "context": source_rows(utterances, max(0, start - 12), start - 1)
                           + source_rows(utterances, end + 1, min(len(utterances) - 1, end + 12))}
            task = f"body-{index:04d}" if allow_repair else f"body-recut-{index:04d}"
            instructions = EVIDENCE_FIRST_INSTRUCTIONS
            if not allow_repair:
                instructions += "\n本轮是一次改切后的独立复审，只能返回pass或reject，repair必须为null。"

            def validate(result):
                verdict = _evidence_verdict(result, current, utterances)
                if verdict == "repair" and not allow_repair:
                    raise IsolatedAgentError("已改切一次，复审必须直接决定通过或淘汰")
                revised = (_evidence_repair(result, current, utterances, batch_id=batch_id,
                    profile=profile, min_duration_s=min_duration_s) if verdict == "repair" else current)
                return verdict, revised

            receipt = call(task, instructions, body_input)
            sessions = [receipt["sessionId"]]
            try:
                verdict, revised = validate(receipt["result"])
            except IsolatedAgentError as error:
                receipt = call(task + "-schema2", instructions + "\n纠正字段、证据或边界指出的错误。",
                               {**body_input, "validationError": str(error)})
                sessions.append(receipt["sessionId"])
                verdict, revised = validate(receipt["result"])
            return verdict, receipt["result"], revised, sessions

        decision, body_review, effective, sessions = assess_evidence(candidate, allow_repair=True)
        initial, repair_history = {}, []
        if decision == "repair":
            initial["initialBodyReview"] = body_review
            repair_history.append(_boundary_audit(body_review, candidate, effective))
            decision, body_review, effective, ids = assess_evidence(effective, allow_repair=False)
            sessions.extend(ids)
        opening = {"level": "unknown", "reason": "尚未评估开头",
                   "perceivedTopic": "未评估", "expectedValue": "未评估", "evidence": []}
        return {"topicIndex": index, "decision": decision, "sessionIds": sessions,
                "effectiveCandidate": copy.deepcopy(effective), "bodyReview": body_review, **initial,
                "review": _body_presentation(body_review, opening, five_dimensions=False),
                "openingAssessment": opening, "repairHistory": repair_history, "openingSearches": []}

    def evaluate_body(candidate):
        if evidence_first:
            return evaluate_evidence_body(candidate)
        index = candidate["topicIndex"]
        if five_dimensions:
            candidate = {**candidate, "hook": None}
        material = blind_material(candidate, utterances)
        body_input = {key: material[key] for key in ("body", "context")}
        instructions = BODY_FIRST_INSTRUCTIONS
        if five_dimensions:
            body_input["account"] = material["account"]
            body_input["accountPositioning"] = {
                account: {"accountName": account,
                          "fixedTopicTags": profile["fixedTagsByAccount"].get(account, [])}
                for account in material["account"]}
            instructions = FIVE_DIMENSION_INSTRUCTIONS
        if whole_source and policy.get("feiyiMonthlyReview"):
            instructions = MONTHLY_INSTRUCTIONS
        elif whole_source:
            instructions += "\n这是一条完整月运口播；保留各分点、结论及原有片尾，检查整体语义是否自洽。"
        task = f"body-{index:04d}"
        receipt = call(task, instructions, body_input)
        sessions = [receipt["sessionId"]]
        try:
            decision = _body_verdict(receipt["result"], body_input["body"], five_dimensions=five_dimensions)
        except IsolatedAgentError as error:
            receipt = call(task + "-schema2", instructions + "\n只纠正输出格式或引用错误。",
                           {**body_input, "validationError": str(error)})
            sessions.append(receipt["sessionId"])
            decision = _body_verdict(receipt["result"], body_input["body"], five_dimensions=five_dimensions)
        body_review = receipt["result"]
        opening = {"level": "unknown", "reason": "尚未评估开头",
                   "perceivedTopic": "未评估", "expectedValue": "未评估", "evidence": []}
        return {"topicIndex": index, "decision": decision, "sessionIds": sessions,
                "effectiveCandidate": copy.deepcopy(candidate), "bodyReview": body_review,
                "review": _body_presentation(body_review, opening, five_dimensions=five_dimensions),
                "openingAssessment": opening,
                "repairHistory": [], "openingSearches": []}

    def prepare_title(item, *, reserved_titles=()):
        from .title_agent import TitleReviewOutputError, prepare_review_title

        try:
            effective, sessions = prepare_review_title(batch_id, item["effectiveCandidate"], utterances,
                item["bodyReview"]["takeaway"], call, reserved_titles=reserved_titles,
                publish_lexicon=publish_lexicon)
        except TitleReviewOutputError as error:
            item["sessionIds"].extend(error.session_ids)
            item.update(decision="needs_human", titleFailure={"reason": str(error),
                                                            "sessionIds": error.session_ids})
            return None
        item["sessionIds"].extend(sessions)
        item["effectiveCandidate"] = effective
        return effective

    def package_body(item):
        if item["decision"] != "pass":
            return item
        effective = prepare_title(item)
        if effective is None:
            return item
        if fast:
            return item
        takeaway = item["bodyReview"]["takeaway"]
        receipt, sessions = judge_opening(effective, task_id=f"open-{item['topicIndex']:04d}")
        item["sessionIds"].extend(sessions)
        opening = receipt["result"]
        item["initialReview"] = _body_presentation(item["bodyReview"], opening, five_dimensions=five_dimensions)
        if search_enabled and opening["level"] in {"weak", "unknown"}:
            current_hook = effective.get("hook")
            preferred = _evidence_entry(item["bodyReview"], effective, utterances) if evidence_first else None
            effective, _, opening, sessions, search = search_opening(
                effective, None, opening, prefix="pick-", takeaway=takeaway, preferred_hook=preferred)
            item["sessionIds"].extend(sessions)
            item["openingSearches"].append(search)
            if effective.get("hook") != current_hook:
                item["repairHistory"].append({"kind": "opening_selection", "instruction": "改用片内原话开头",
                                              "beforeRange": search["bodyRange"], "afterRange": search["bodyRange"]})
        item.update(effectiveCandidate=effective, openingAssessment=opening,
                    review=_body_presentation(item["bodyReview"], opening, five_dimensions=five_dimensions))
        return item

    def evaluate(candidate):
        index = candidate["topicIndex"]
        if prepare_candidate:
            candidate = prepare_candidate(candidate, "", call)
        print(f"[独立审核] D{index}，共 {len(candidates)} 条，每条新会话", flush=True)
        material, result, opening, sessions = assess(candidate)
        if candidate.get("titleSessionId"):
            sessions.insert(0, candidate["titleSessionId"])
        initial_review = copy.deepcopy(result)
        decision = validate_result(result, material, binary=binary)
        effective = candidate
        repair_history = []
        opening_searches = []
        if search_enabled and body_is_sound(result) and opening["level"] in {"weak", "unknown"}:
            effective, result, opening, ids, search_audit = search_opening(candidate, result, opening, prefix="pick-")
            sessions += ids
            opening_searches.append(search_audit)
            repair_history.append({"kind": "opening_selection", "instruction": "保持完整正文，在片内重选不超过5秒的原话高光并独立复审",
                "beforeRange": [candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]],
                "afterRange": [effective["startUtteranceIndex"], effective["endUtteranceIndex"]]})
            decision = validate_result(result, blind_material(effective, utterances), binary=binary)
            # Opening alternatives are one bounded attempt, not an instruction to shorten the body.
            if decision == "repair":
                decision = "reject" if binary else "needs_human"
        if decision == "repair":
            start = max(0, candidate["startUtteranceIndex"] - 12)
            end = min(len(utterances) - 1, candidate["endUtteranceIndex"] + 12)
            repair_material = {"accounts": candidate["account"], "fixedTags": profile["fixedTagsByAccount"],
                "repairInstruction": result["repairInstruction"],
                "previousRange": [candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]],
                "source": source_rows(utterances, start, end)}
            repair_prompt = PRODUCER_INSTRUCTIONS + "\n本轮只修复正文的独立完整性、忠实性或跑题问题，保留完整故事所需展开；不能仅为开头吸引力缩短正文。只返回一个候选，不能换成无关选题。开头高光允许片内前置再接连续正文。"
            repair_prompt = repair_prompt.replace(f"{MIN_DURATION_S:g}~", f"{min_duration_s:g}~", 1)
            repair_prompt = repair_prompt.replace(f"{MIN_DURATION_S:g}秒", f"{min_duration_s:g}秒")
            # An oversized repair becomes an exception, never a silently truncated task.
            if input_bytes(repair_prompt, repair_material) <= int(
                    (manifest.get("isolatedTopics") or {}).get("requestBytes", 24000)):
                fix = call(f"repair-{index:04d}", repair_prompt, repair_material)
                repair_sessions = [fix["sessionId"]]
                proposals = fix["result"].get("proposals")
                if binary and proposals == [] and str(fix["result"].get("noCandidatesReason") or "").strip():
                    repair_history.append({"instruction": result["repairInstruction"],
                        "beforeRange": [candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]],
                        "afterRange": [candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]],
                        "unsuccessfulReason": fix["result"]["noCandidatesReason"]})
                    return {"topicIndex": index, "decision": "reject", "sessionIds": [*sessions, *repair_sessions],
                        "effectiveCandidate": candidate, "review": result, "openingAssessment": opening,
                        "initialReview": initial_review, "repairHistory": repair_history,
                        "openingSearches": opening_searches}
                if not isinstance(proposals, list) or len(proposals) != 1:
                    raise IsolatedAgentError("修复必须只返回一个候选")
                proposed = {**proposals[0], "topicIndex": 1}
                if not start <= proposed["startUtteranceIndex"] <= proposed["endUtteranceIndex"] <= end:
                    raise IsolatedAgentError("修复越过提供的原文")
                if (proposed["endUtteranceIndex"] < candidate["startUtteranceIndex"]
                        or proposed["startUtteranceIndex"] > candidate["endUtteranceIndex"]):
                    raise IsolatedAgentError("修复换成了无关范围")
                def validate_repair(item):
                    if not start <= item["startUtteranceIndex"] <= item["endUtteranceIndex"] <= end:
                        raise TopicProposalError("修复越过提供的原文")
                    if (item["endUtteranceIndex"] < candidate["startUtteranceIndex"]
                            or item["startUtteranceIndex"] > candidate["endUtteranceIndex"]):
                        raise TopicProposalError("修复换成了无关范围")
                    if (item["startUtteranceIndex"] == candidate["startUtteranceIndex"]
                            and item["endUtteranceIndex"] == candidate["endUtteranceIndex"]
                            and candidate.get("overlapReason")
                            and not _normalize_overlap_reason(item.get("overlapReason"))):
                        # A one-item repair cannot see other topics. When the
                        # body is unchanged, retain the existing comparison;
                        # do not replace it with 'no previous candidate'.
                        item = {**item, "overlapReason": candidate["overlapReason"]}
                    return validate_topic_payload({"batchId": batch_id,
                        "sourceFingerprint": source_fingerprint(utterances), "proposals": [{**item, "topicIndex": 1}]},
                        utterances, batch_id=batch_id, fingerprint=source_fingerprint(utterances),
                        profile=profile, min_duration_s=min_duration_s)[0]
                try:
                    checked = validate_repair(proposed)
                except TopicProposalError as error:
                    if not binary:
                        raise
                    fixed_schema = call(f"repair-{index:04d}-schema2", repair_prompt +
                        "\n本次仅纠正修复输出的字段校验错误，不另换题，不进行第二次业务修复。",
                        {**repair_material, "previousResult": fix["result"], "validationError": str(error)})
                    repair_sessions.append(fixed_schema["sessionId"])
                    proposals = fixed_schema["result"].get("proposals")
                    if not isinstance(proposals, list) or len(proposals) != 1:
                        raise IsolatedAgentError("修复字段纠错必须只返回一个候选")
                    checked = validate_repair(proposals[0])
                effective = {**checked, "topicIndex": index}
                if prepare_candidate:
                    effective["repairDirective"] = result["repairInstruction"]
                    effective = prepare_candidate(effective, "re", call)
                repair_history.append({"instruction": result["repairInstruction"],
                    "beforeRange": [candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]],
                    "afterRange": [effective["startUtteranceIndex"], effective["endUtteranceIndex"]],
                    "overlapReasonSource": "original_candidate_same_range" if (
                        checked.get("overlapReason") and checked.get("overlapReason") == candidate.get("overlapReason")
                        and checked["startUtteranceIndex"] == candidate["startUtteranceIndex"]
                        and checked["endUtteranceIndex"] == candidate["endUtteranceIndex"]
                        and not _normalize_overlap_reason(proposals[0].get("overlapReason"))) else "repair_proposal"})
                material, result, opening, re_sessions = assess(effective, prefix="re")
                sessions += [*repair_sessions, *re_sessions]
                if effective.get("titleSessionId"):
                    sessions.append(effective["titleSessionId"])
                decision = validate_result(result, material, binary=binary)
                if search_enabled and body_is_sound(result) and opening["level"] in {"weak", "unknown"}:
                    effective, result, opening, ids, search_audit = search_opening(effective, result, opening, prefix="repick-")
                    sessions += ids
                    opening_searches.append(search_audit)
                    decision = validate_result(result, blind_material(effective, utterances), binary=binary)
            if decision == "repair":
                decision = "reject" if binary else "needs_human"
        return {"topicIndex": index, "decision": decision, "sessionIds": sessions,
                          "effectiveCandidate": effective, "review": result,
                          "openingAssessment": opening, "initialReview": initial_review,
                          "repairHistory": repair_history, "openingSearches": opening_searches}
    def evaluate_all(action, items):
        if workers == 1:
            return list(map(action, items))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="topic-review") as pool:
            return list(pool.map(action, items))

    course = None
    course_prompt = None
    if fast:
        from .fast_topics import editor_items
        course, verdicts = course_editor.selected(manifest, audit, candidates)
        if course:
            used_sessions.add(course["sessionId"])
            used_sessions.update(course.get("sessionIds", []))
            course_prompt = read_json(course_editor.report_path(manifest))["prompt"]
        decisions = editor_items(candidates, audit, utterances, verdicts if course else None)
        dedup_audit = {}
    else:
        decisions = evaluate_all(evaluate_body if body_first else evaluate, candidates)
        dedup_audit = finalize_overlaps(decisions, candidates, utterances, call, budget=budget)
    if body_first:
        from . import config
        from .title_agent import load_publish_lexicon
        publish_lexicon = None
        if (config.CORRECTION_LEXICON_BASE_TOKEN and config.CORRECTION_LEXICON_TABLE_ID
                and any(item["decision"] == "pass" for item in decisions)):
            publish_lexicon = load_publish_lexicon()
        decisions = evaluate_all(package_body, decisions)
        used_titles = set()
        for item in decisions:
            if item["decision"] != "pass":
                continue
            candidate = item["effectiveCandidate"]
            if candidate["publishTitle"] in used_titles:
                candidate = prepare_title(item, reserved_titles=sorted(used_titles))
                if candidate is None:
                    continue
            used_titles.add(candidate["publishTitle"])
    approved = [item["effectiveCandidate"] for item in decisions if item["decision"] == "pass"]
    # Keep original stable D indices while checking duplicate boundaries across the approved set.
    if approved:
        validated = validate_topic_payload({"batchId": batch_id,
            "sourceFingerprint": source_fingerprint(utterances),
            "proposals": [{**c, "topicIndex": i} for i, c in enumerate(approved, 1)]},
            utterances, batch_id=batch_id, fingerprint=source_fingerprint(utterances),
            profile=profile, min_duration_s=min_duration_s, whole_source=whole_source, editor=fast)
        approved = [{**original, **c, "topicIndex": original["topicIndex"]} for c, original in zip(validated, approved)]
    report = {"version": 2, "reviewRulesVersion": REVIEW_RULES_VERSION,
        "binaryDecisions": binary, "batchId": batch_id, "reviewedAt": int(time.time() * 1000),
        "sourceFingerprint": source_fingerprint(utterances),
        "topicRoundKey": active_round["key"],
        "candidatesFingerprint": fingerprint(candidates), "generationAuditFingerprint": fingerprint(audit),
        "rulesFingerprint": _rules_fingerprint(policy, audit=audit, course_prompt=course_prompt),
        **dedup_audit, "approvedCandidates": approved,
        "approvedFingerprint": fingerprint(approved), "items": decisions,
        "counts": {name: sum(item["decision"] == name for item in decisions)
                   for name in ("pass", "reject", "needs_human")}}
    if course:
        report["courseEditor"] = course
        report["courseEditorPrompt"] = course_prompt
    write_json(directory / REPORT_JSON, report)
    update_manifest(batch_id, artifacts={"topicReview": REPORT_JSON, "topicReviewCounts": report["counts"]})
    return report


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("run", choices=["run"])
    parser.add_argument("--job", required=True)
    args = parser.parse_args()
    report = run(args.job)
    print(json.dumps(report["counts"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
