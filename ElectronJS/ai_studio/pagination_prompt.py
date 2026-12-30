"""Shared generation guidance. Does not alter workflow or replay semantics."""

PAGINATION_PLAN = """
分页采集时，保留用户指定的范围、顺序和停止条件。连续多页若处理方式相同，用一段自然语言概括逐页循环及页内逐条采集，
即使用户列举了每个页码也不要逐页复制计划。区分前 N 页、最多 N 页、直到末页和前 N 条记录。"""

# A compilable example of the loop alone. The planner only receives PAGINATION_PLAN.
PAGINATION_EXAMPLE = """{"op":"loop","kind":"count","count":4,"steps":[
  {"op":"wait","xpath":"//main//article/h2"},
  {"op":"loop","kind":"xpath","xpath":"//main//article","steps":[
    {"op":"extract","fields":[{"name":"名称","xpath":"./h2","attribute":"text"}],"new_line":true}
  ]},
  {"op":"condition","branches":[
    {"type":"element","xpath":"//nav[.//*[@aria-current='page' and number(.) < 4]]//a[@rel='next' and @href]","steps":[
      {"op":"click","xpath":"//nav//a[@rel='next' and @href]"}
    ]},
    {"type":"default","steps":[{"op":"break"}]}
  ]}
]}"""

PAGINATION_PROMPT = """
【分页采集，适用于新建或修改分页逻辑】
连续多页的行结构、采集字段和翻页动作相同时，首选一个 EasySpider 原生外层循环。即使只有两三页、用户逐页列举或探索时逐页验证，
交付时也只写一份循环体。不要复制多段“采集→翻页→等待”，不要用大段 JS 包办。只修改授权区间，保留无关的已有步骤。
搜索和筛选只在循环前执行一次。外层按页，内层用 loop(kind="xpath") 遍历本页数据行并用相对 XPath 的 extract 逐行输出。
普通列表或表格中，能用行内元素的 text、href、src 等属性直接取得的列，合在同一个原生 extract 中。即使需要 JS 判断加载状态，
页内仍使用 XPath 行循环。不要为了批量读取或把相对链接转为绝对链接而改用 extract_rows。只有原生提取无法表达时才考虑脚本。
把每页共用的就绪等待放在外层循环开头，首轮也会执行。不要在进入循环前或点击后再重复相同等待。保留必要的不同就绪条件。
翻页条件和 click 放在内层循环结束后、外层循环以内。末页行数少、下一页消失或禁用都可用同一套流程处理。

示例：从第 1 页起最多采集 4 页目录的名称。假设整页导航完成即显示新数据，当前页为纯数字，末页无下一页链接。分页部分为
""" + PAGINATION_EXAMPLE + """
按实际 DOM、起始页、目标范围和列名替换示例。外层 count 是采集页数，条件中的结束页是起始页加页数减一，二者需同步。
固定 N 页用 loop(kind="count",count=N)，先等待本页就绪并采完。仅当未到目标末页且下一页可用时点击一次。
count 限制迭代次数，不能阻止末轮多点一次，翻页条件必须同时考虑用户范围和自然末页。只采一页时无需外层循环。
没有可靠页码时可先采第一页，N>1 时循环 N-1 次，每轮先检查并翻页，再等待和采集。直到自然末页时按下一页是否可用退出，
不能把 max_iterations 当业务目标。用户要求必须 N 页却不足时明确报告，不重复凑数。前 N 条记录不能当作 N 页。
反例：刚翻到目标页或发现没有下一页便在采集前退出，会漏掉最后一页。整页导航会丢失 window.rpa 等 JS 全局变量。
异步表格反例：页码已变但仍显示旧行。应等数据实际更新后再采集，结合加载标志、目标页码、行键序列等证据，不只等固定秒数或首行变化。
优先使用原生 element 条件、click 和 XPath 等待。仅在允许脚本且确有必要时用简短 JS 辅助判断或等待，querySelector(All) 只接受 CSS。
交付前自查：普通多页列表是否只有一个按页循环、一个 XPath 行循环和一份字段定义？采满 N 页应只翻 N-1 次，增加页数时节点数应基本不变。
仅在不同页面确实需要不同操作或用户明确要求时逐页拆开。
"""
