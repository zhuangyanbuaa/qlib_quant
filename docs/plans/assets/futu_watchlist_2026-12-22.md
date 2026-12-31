# 富途自选重组清单（基于 2026-12-22 导出）

原 404 只 → 新 214 只；新增 41 只；删除 231 只。
★ = 原名单没有、需新加（代码已在富途本机行情库核对存在）。

## 一、新分组

### daily（19）
_每天的首屏，按此顺序：大盘 → 宏观 → AI 主线 → 亚洲。相对富途现状：加 RSP IGV USDindex，移出 .SPX VOO .IXIC .SOX。唯一允许与其他组重复_

SPY 标普500ETF-SPDR  QQQ 纳指100ETF-Invesco QQQ Trust  RSP★  .RUT 罗素2000指数  .VIX 标普500波动率指数  US10Y 美国10年期国债收益率  USDindex 美元指数  USDJPY 美元/日元  CLmain WTI原油期货主连 (2702)  BTC 比特币  SOXX 半导体ETF-iShares  SOXL 三倍做多半导体ETF-Direxion  IGV★  LIST2548 AI芯片  LIST23979 光通信  NVDA 英伟达  MU 美光科技  .N225 日经225  .KOSPI 韩国综合指数

### ① 大盘与风格（12）
_RSP/SPY 看广度；HYG/IEF 看信用；IWF/IWD 成长对价值；SPHB/SPLV 高贝塔对低波，看风险偏好_

SPY 标普500ETF-SPDR  QQQ 纳指100ETF-Invesco QQQ Trust  .RUT 罗素2000指数  RSP★  .SOX 费城半导体指数  .VIX 标普500波动率指数  HYG★  IEF★  IWF★  IWD★  SPHB★  SPLV★

### ② 宏观与跨市场（11）
US10Y 美国10年期国债收益率  US12M 美国1年期国债收益率  USDindex 美元指数  USDJPY 美元/日元  XAUUSD 黄金/美元  CLmain WTI原油期货主连 (2702)  BTC 比特币  .N225 日经225  .KOSPI 韩国综合指数  800000 恒生指数  000300 沪深300

### ③ 行业ETF（与APP一致）（12）
_= configs/strategy/sector_signal_map.yaml 的 12 个；VOX 可换 XLC、VNQ 可换 XLRE，但 APP 用的是 VOX/VNQ_

SOXX 半导体ETF-iShares  XLK★  VOX★  XLY★  XLP★  XLV★  XLF★  XLI★  XLE★  XLU 公用事业精选行业指数ETF-SPDR  XLB★  VNQ★

### ④ 细分行业ETF（21）
_只在富途看，APP 不用_

SMH 半导体指数ETF-VanEck  DTCR Global X Data Center & Digital Infrastructure ETF  DRAM Roundhill Memory ETF  IGV★  SKYY★  CIBR★  XBI 标普生物科技ETF-SPDR  IHI★  KRE★  XHB★  XRT★  ITA★  IYT★  XOP★  XME★  TAN★  URA★  GRID★  UFO★  KWEB★  GDX★

### ⑤ 富途概念板块（3）
_光通信 / 存储概念 / AI芯片，没有合适 ETF 才保留_

LIST23979 光通信  LIST23925 存储概念  LIST2548 AI芯片

### ⑥ 半导体龙头（11）
_GPU/CPU 5 + 定制网络 2 + 代工 1 + 存储 1 + 设备 2；富途看 11 只，APP rotation_leaders 按 plan 仍限 8 只_

NVDA 英伟达  AMD 美国超微公司  INTC 英特尔  ARM Arm Holdings  QCOM 高通  AVGO 博通  MRVL 迈威尔科技  TSM 台积电  MU 美光科技  ASML 阿斯麦  LRCX 泛林集团

### ⑦ AI基建龙头（13）
_光通信网络 3 / 存储 7（海力士ADR·硬盘·闪存·主控·存储系统；P = Everpure，原 Pure Storage/PSTG） / 数据中心 3_

ANET Arista Networks  COHR Coherent  LITE Lumentum  SKHY SK海力士  STX 希捷科技  WDC 西部数据  SNDK 闪迪  SIMO 慧荣科技  NTAP 美国网存  P Everpure  VRT Vertiv Holdings  DELL 戴尔科技  EQIX 易昆尼克斯

### ⑧ AI应用（20）
_大模型 ANT（Anthropic）/ 数据/决策 PLTR / 企业软件 NOW CRM SAP ADBE INTU WDAY / 数据基础 SNOW DDOG MDB / 安全 CRWD PANW ZS NET / 广告消费 APP RDDT DUOL / 小票 SOUN PATH；大模型平台（MSFT GOOGL META AMZN ORCL）在 ⑨，ETF 看 ④ 的 IGV_

ANT Anthropic  PLTR Palantir  NOW ServiceNow  CRM 赛富时  SAP SAP SE  ADBE Adobe  INTU 财捷  WDAY Workday  SNOW Snowflake  DDOG Datadog  MDB MongoDB  CRWD CrowdStrike  PANW Palo Alto Networks  ZS Zscaler  NET Cloudflare  APP★  RDDT Reddit  DUOL 多邻国  SOUN SoundHound AI  PATH UiPath

### ⑨ 行业龙头（33）
_科技/通信/可选/金融/医疗/工业/公用/能源/必需/材料/地产 各 3（地产 2 + ⑦ 的 EQIX）；另加太空龙头 SPCX（SpaceX）_

MSFT 微软  AAPL 苹果  ORCL 甲骨文  GOOGL 谷歌-A  META Meta Platforms  NFLX 奈飞  AMZN 亚马逊  TSLA 特斯拉  BKNG Booking Holdings  JPM 摩根大通  GS 高盛  V Visa  LLY 礼来  UNH 联合健康  ISRG 直觉外科公司  GEV GE Vernova  ETN 伊顿  PWR 广达服务  VST Vistra Energy  CEG Constellation Energy  NEE 新纪元能源  XOM 埃克森美孚  COP 康菲石油  OXY 西方石油  COST★  WMT★  PG★  LIN 林德气体  MP MP Materials  FCX★  PLD★  DLR 数字房地产信托公司  SPCX SpaceX

### ⑩ 行业二线（≤50）（39）
_半导体9+EDA2+2 / 连接网络3 / 软件1 / 互联网5+媒体2 / 金融4+6 / 电力3 / 医疗1 / 工业1；比龙头低一档，不进 rotation_leaders_

AMAT 应用材料  KLAC 科磊  TXN 德州仪器  ADI 亚德诺  ON 安森美半导体  MCHP 微芯科技  TER 泰瑞达  AMKR 艾马克技术  TSEM Tower半导体  APH 安费诺  GLW 康宁  CSCO 思科  BABA 阿里巴巴  PDD 拼多多  SHOP Shopify  UBER 优步  MELI MercadoLibre  MA 万事达  BAC 美国银行  BX 黑石  KKR KKR & Co  POWL Powell Industries  BE Bloom Energy  FLNC Fluence Energy  CDNS 铿腾电子  SNPS 新思科技  NXPI 恩智浦  MPWR Monolithic Power Systems  IBM IBM Corp  DIS 迪士尼  SPOT Spotify Technology  WFC 富国银行  MS 摩根士丹利  AXP 美国运通  BLK 贝莱德  SCHW 嘉信理财  BRK.B 伯克希尔-B  ABT 雅培  TT Trane技术

### ⑪ 观察池（≤30，每季清理）（27）
CRDO Credo Technology  ALAB Astera Labs  AAOI Applied Optoelectronics  FN Fabrinet  CIEN Ciena  LPTH LightPath Technologies  AXTI AXT Inc  CRWV CoreWeave  NBIS NEBIUS  SMCI 超微电脑  IREN IREN Ltd  CIFR Cipher Digital  WULF TeraWulf  CORZ Core Scientific  APLD Applied Digital  OKLO Oklo Inc  SMR NuScale Power  IONQ IonQ Inc  COIN Coinbase  HOOD Robinhood  MSTR Strategy  SOFI SoFi Technologies  HIMS Hims & Hers Health  RKLB Rocket Lab  ASTS AST SpaceMobile  WYFI WhiteFiber  AMPG AmpliTech Group

### ⑫ 交易工具（4）
_杠杆/反向，不作观察指标_

SOXL 三倍做多半导体ETF-Direxion  SOXS 三倍做空半导体ETF-Direxion  NVDU 2倍做多NVDA ETF-Direxion  NVDS 1.5倍做空NVDA ETF-Tradr

### ⑬ 海外（8）
_285A = 铠侠 Kioxia（东证）；海力士用 ⑦ 的 SKHY_

00700 腾讯控股  002594 比亚迪  601127 赛力斯  688256 寒武纪  8035 Tokyo Electron  285A★  7203 丰田汽车  ATEYY 爱德万测试(ADR)

## 二、删除的分组

daily 保留并按上面调整，其余原分组在新分组建好后删除：核心算力与芯片、光通信与光模块、存储、服务器液冷数据中心、电力核能电网、list小鱼、list_serenity、LLM云计算、半导体设备与封测、传统芯片、list_AI、消费电子&互联网&新能源车、金融&资管&加密、太空、AI半导体ETF、指数板块、汇率、健康

## 三、删除的标的（231）

「APP」列 = repo 的正式关注池（configs/universe，非 raw）仍跟踪。想救回的，挪进⑩行业二线或⑪观察池并挤掉一只。

| 代码 | 名称 | 原分组 | APP |
|---|---|---|---|
| AIQ | 人工智能与科技ETF-Global X | AI半导体ETF |  |
| AIS | VistaShares Artificial Intelligence Supercycle ETF | AI半导体ETF |  |
| BOTZ | Global X Robotics & Artificial Intelligence Thematic ETF | AI半导体ETF |  |
| CHAT | ROUNDHILL GENERATIVE AI & TECHNOLOGY ETF | AI半导体ETF |  |
| SOXQ | INVESCO PHLX SEMICONDUCTOR ETF | AI半导体ETF |  |
| LIST20077 | 半导体精选 | AI半导体ETF、指数板块 |  |
| LIST2015 | 半导体 | AI半导体ETF、指数板块 |  |
| LIST2016 | 半导体设备与材料 | AI半导体ETF、指数板块 |  |
| LIST2136 | 人工智能 | AI半导体ETF、指数板块 |  |
| LIST2540 | 云计算服务商 | AI半导体ETF、指数板块 |  |
| .IXIC | 纳斯达克综合指数 | daily、指数板块 |  |
| .SPX | 标普500指数 | daily、指数板块 |  |
| VOO | 标普500ETF-Vanguard | daily、指数板块 |  |
| CCJ | Cameco | list_AI | ✓ |
| RMBS | Rambus | list_AI |  |
| CRCL | Circle | list_serenity |  |
| IBIT | 比特币ETF-iShares | list_serenity |  |
| JBL | 捷普科技 | list_serenity |  |
| VPG | Vishay精密集团 | list_serenity |  |
| ONDS | Ondas | list小鱼 |  |
| SIVEF | SIVERS SEMICONDUCTORS AB | list小鱼 |  |
| GOOG | 谷歌-C | list小鱼、LLM云计算 | ✓ |
| ASX | 日月光半导体 | list小鱼、半导体设备与封测、list_AI | ✓ |
| OPEN | Opendoor Technologies | list小鱼、消费电子&互联网&新能源车 | ✓ |
| ALGM | Allegro Microsystems | 传统芯片、list_AI | ✓ |
| ALMU | Aeluma Inc | 传统芯片、list_AI | ✓ |
| AMBA | 安霸 | 传统芯片、list_AI | ✓ |
| CRUS | 凌云半导体 | 传统芯片、list_AI | ✓ |
| GFS | GlobalFoundries | 传统芯片、list_AI | ✓ |
| HLIT | 谐波 | 传统芯片、list_AI | ✓ |
| INDI | indie Semiconductor | 传统芯片、list_AI | ✓ |
| MXL | MaxLinear | 传统芯片、list_AI | ✓ |
| NVTS | 纳微半导体 | 传统芯片、list_AI | ✓ |
| SLAB | 芯科实验室 | 传统芯片、list_AI | ✓ |
| STM | 意法半导体 | 传统芯片、list_AI | ✓ |
| SWKS | 思佳讯 | 传统芯片、list_AI | ✓ |
| SYNA | Synaptics | 传统芯片、list_AI | ✓ |
| VICR | Vicor电子 | 传统芯片、list_AI | ✓ |
| VSH | 威世科技 | 传统芯片、list_AI | ✓ |
| WOLF | Wolfspeed | 传统芯片、list_AI | ✓ |
| LIST2152 | 减肥药概念 | 健康 |  |
| VKTX | Viking Therapeutics | 健康 | ✓ |
| FORM | FormFactor | 光通信与光模块、list_AI | ✓ |
| IPGP | IPG光电 | 光通信与光模块、list_AI | ✓ |
| LASR | nLIGHT | 光通信与光模块、list_AI | ✓ |
| LWLG | Lightwave Logic | 光通信与光模块、list_AI | ✓ |
| MKSI | MKS仪器 | 光通信与光模块、list_AI | ✓ |
| MTSI | MACOM Technology Solutions | 光通信与光模块、list_AI | ✓ |
| VIAV | Viavi Solutions | 光通信与光模块、list_AI | ✓ |
| EUV | Corgi Lithography & Semiconductor Photonics ETF | 光通信与光模块、list_AI、AI半导体ETF |  |
| SMTC | 先科电子 | 光通信与光模块、list_serenity、传统芯片、list_AI | ✓ |
| ACMR | ACM Research | 半导体设备与封测、list_AI | ✓ |
| AEHR | Aehr Test Systems | 半导体设备与封测、list_AI | ✓ |
| ENTG | 英特格 | 半导体设备与封测、list_AI | ✓ |
| ICHR | Ichor Holdings | 半导体设备与封测、list_AI | ✓ |
| KLIC | 库力索法半导体 | 半导体设备与封测、list_AI | ✓ |
| NVMI | Nova | 半导体设备与封测、list_AI | ✓ |
| PENG | Penguin Solutions | 半导体设备与封测、list_AI | ✓ |
| UCTT | 超科林半导体 | 半导体设备与封测、list_AI | ✓ |
| MARS | Roundhill Space & Technology ETF | 太空 | ✓ |
| RDW | Redwire | 太空 | ✓ |
| SATL | Satellogic | 太空 | ✓ |
| SIDU | Sidus Space | 太空 | ✓ |
| SPIR | Spire Global | 太空 | ✓ |
| NASA | Tema Space Innovators ETF | 太空、指数板块 | ✓ |
| .DJI | 道琼斯指数 | 指数板块 |  |
| .JPXN400 | JPX-日经400指数 | 指数板块 |  |
| 000001 | 上证指数 | 指数板块 |  |
| 159943 | 深证成指ETF大成 | 指数板块 |  |
| 399001 | 深证成指 | 指数板块 |  |
| 510210 | 上证指数ETF富国 | 指数板块 |  |
| ARKK | 创新ETF-ARK | 指数板块 |  |
| JEPI | JPMorgan Equity Premium Income ETF | 指数板块 |  |
| LIST2004 | 互联网内容与信息 | 指数板块 |  |
| LIST2058 | 油气勘探与开发 | 指数板块 |  |
| LIST2075 | 消费电子产品 | 指数板块 |  |
| LIST2139 | 虚拟现实 | 指数板块 |  |
| LIST2157 | 美国知名零售商 | 指数板块 |  |
| LIST2224 | 综合油气 | 指数板块 |  |
| LIST2249 | 资产管理 | 指数板块 |  |
| LIST2252 | 信息技术服务 | 指数板块 |  |
| LIST2429 | 多元化保险 | 指数板块 |  |
| LIST2431 | 互联网零售 | 指数板块 |  |
| LIST2433 | 社交媒体 | 指数板块 |  |
| LIST2439 | 搜索引擎 | 指数板块 |  |
| LIST2442 | 5G概念 | 指数板块 |  |
| LIST2444 | 无人驾驶 | 指数板块 |  |
| LIST2468 | 汽车制造 | 指数板块 |  |
| LIST2470 | 应用软件 | 指数板块 |  |
| LIST2481 | 多元化银行 | 指数板块 |  |
| LIST2492 | 计算机硬件 | 指数板块 |  |
| LIST2508 | 软件基础设施 | 指数板块 |  |
| LIST2517 | 热门中概股 | 指数板块 |  |
| LIST2518 | 明星科技股 | 指数板块 |  |
| LIST2520 | SaaS概念 | 指数板块 |  |
| LIST2547 | 充电桩 | 指数板块 |  |
| LIST2568 | 新能源汽车 | 指数板块 |  |
| LIST2570 | 网络安全概念 | 指数板块 |  |
| LIST2571 | ESG概念 | 指数板块 |  |
| LIST2579 | 智能家居 | 指数板块 |  |
| LIST2589 | 财产管理 | 指数板块 |  |
| LIST2594 | 量子计算概念 | 指数板块 |  |
| LIST2653 | 机器人概念股 | 指数板块 |  |
| LIST2999 | 巴菲特持仓 | 指数板块 |  |
| QQQM | NASDAQ100指数ETF-Invesco | 指数板块 |  |
| USO | 美国原油ETF | 指数板块 |  |
| LIST20010 | 加密货币概念股 | 指数板块、汇率 |  |
| FPS | Forgent Power Solutions | 服务器液冷数据中心、list_AI | ✓ |
| HPE | 慧与科技 | 服务器液冷数据中心、list_AI | ✓ |
| MOD | 摩丁制造 | 服务器液冷数据中心、list_AI | ✓ |
| NVT | nVent Electric | 服务器液冷数据中心、list_AI | ✓ |
| TEL | 泰科电子 | 服务器液冷数据中心、list_AI | ✓ |
| TTMI | TTM科技 | 服务器液冷数据中心、list小鱼、list_AI | ✓ |
| JPYCNY | 日元/人民币 | 汇率 |  |
| USDCNY | 美元/人民币 | 汇率 |  |
| ABNB | 爱彼迎 | 消费电子&互联网&新能源车 | ✓ |
| DASH | DoorDash | 消费电子&互联网&新能源车 | ✓ |
| EXPE | Expedia | 消费电子&互联网&新能源车 | ✓ |
| JD | 京东 | 消费电子&互联网&新能源车 | ✓ |
| LI | 理想汽车 | 消费电子&互联网&新能源车 | ✓ |
| PINS | Pinterest | 消费电子&互联网&新能源车 | ✓ |
| QS | QuantumScape | 消费电子&互联网&新能源车 |  |
| SNAP | Snap Inc | 消费电子&互联网&新能源车 | ✓ |
| TM | 丰田汽车 | 消费电子&互联网&新能源车 | ✓ |
| TWLO | Twilio | 消费电子&互联网&新能源车 | ✓ |
| XPEV | 小鹏集团 | 消费电子&互联网&新能源车 | ✓ |
| Z | Zillow-C | 消费电子&互联网&新能源车 | ✓ |
| ZG | Zillow-A | 消费电子&互联网&新能源车 | ✓ |
| APO | 阿波罗全球管理 | 消费电子&互联网&新能源车、金融&资管&加密 | ✓ |
| C | 花旗集团 | 消费电子&互联网&新能源车、金融&资管&加密 | ✓ |
| CB | 安达保险 | 消费电子&互联网&新能源车、金融&资管&加密 | ✓ |
| PGR | 前进保险 | 消费电子&互联网&新能源车、金融&资管&加密 | ✓ |
| TRV | 旅行者财产险集团 | 消费电子&互联网&新能源车、金融&资管&加密 | ✓ |
| SBGSY | SCHNEIDER ELECTRIC SE UNSPON ADR EA REPR 0.20 ORD SHS | 电力核能电网 | ✓ |
| AMSC | 美国超导 | 电力核能电网、list_AI | ✓ |
| EOSE | Eos Energy | 电力核能电网、list_AI | ✓ |
| UUUU | Energy Fuels | 电力核能电网、list_AI | ✓ |
| FUTU | 富途控股 | 金融&资管&加密 | ✓ |
| 07709 | 南方东英SK海力士每日杠杆最多 (2x) 产品 | （未分组） |  |
| ACGL | 艾奇资本 | （未分组） |  |
| ACLS | Axcelis Technologies | （未分组） | ✓ |
| ACN | 埃森哲 | （未分组） |  |
| ADSK | 欧特克 | （未分组） |  |
| AEG | 荷兰全球保险 | （未分组） |  |
| AFG | 美国金融 | （未分组） |  |
| AFL | 美国家庭寿险 | （未分组） |  |
| AIG | 美国国际集团 | （未分组） |  |
| ALL | 好事达 | （未分组） |  |
| ALOY | REalloys | （未分组） |  |
| AMP | 阿莫斯莱斯金融 | （未分组） |  |
| ARCC | 阿瑞斯 | （未分组） |  |
| ARES | Ares Management | （未分组） |  |
| AVEX | AEVEX Corp | （未分组） |  |
| AYI | Acuity | （未分组） |  |
| BAM | 布鲁克菲尔德资产管理 | （未分组） |  |
| BEN | Franklin Templeton | （未分组） |  |
| BLDR | Builders FirstSource | （未分组） |  |
| BN | Brookfield | （未分组） |  |
| BNY | 纽约梅隆银行 | （未分组） |  |
| BRK.A | 伯克希尔-A | （未分组） |  |
| CAMT | 康特科技 | （未分组） | ✓ |
| CARR | 开利全球 | （未分组） | ✓ |
| CG | 凯雷 | （未分组） |  |
| CINF | 辛辛纳提金融 | （未分组） |  |
| CLS | 天弘科技 | （未分组） |  |
| CNA | CNA金融 | （未分组） |  |
| COHU | 科休半导体 | （未分组） | ✓ |
| CRBG | Corebridge Financial | （未分组） |  |
| CSL | 卡莱尔伙伴 | （未分组） |  |
| DBX | Dropbox | （未分组） |  |
| DLR.PRJ | DIGITAL REALTY TRUST INC CUMULATIVE RED PREF SHARES SER J USD25 | （未分组） |  |
| DOCU | DocuSign | （未分组） |  |
| EQH | Equitable | （未分组） |  |
| ERIC | 爱立信 | （未分组） |  |
| FBIN | Fortune Brands Innovations | （未分组） |  |
| FLEX | 伟创力 | （未分组） |  |
| FNF | 富达国民金融 | （未分组） |  |
| FTNT | 飞塔信息 | （未分组） | ✓ |
| GL | Globe Life | （未分组） |  |
| GTLB | Gitlab | （未分组） |  |
| HIG | 哈特福德金融 | （未分组） |  |
| HPQ | 惠普 | （未分组） | ✓ |
| HUBB | 哈勃集团 | （未分组） | ✓ |
| IBKR | 盈透证券 | （未分组） |  |
| JCI | 江森自控 | （未分组） |  |
| L | 洛斯公司 | （未分组） |  |
| LECO | 林肯电气 | （未分组） |  |
| LII | 雷诺士 | （未分组） |  |
| LOGI | 罗技 | （未分组） |  |
| LSCC | 莱迪思半导体 | （未分组） | ✓ |
| MARA | MARA Holdings | （未分组） |  |
| MAS | 马斯科 | （未分组） |  |
| MBLY | Mobileye Global | （未分组） |  |
| MET | 大都会人寿 | （未分组） |  |
| MFC | 宏利金融 | （未分组） |  |
| MKL | Markel Group | （未分组） |  |
| MPC | 马拉松原油 | （未分组） |  |
| MSI | 摩托罗拉解决方案 | （未分组） |  |
| NIO | 蔚来 | （未分组） |  |
| NOK | 诺基亚 | （未分组） |  |
| NTRS | 北方信托 | （未分组） |  |
| OC | 欧文斯科宁 | （未分组） |  |
| OLED | Universal Display | （未分组） |  |
| ONTO | Onto Innovation | （未分组） | ✓ |
| OVV | Ovintiv | （未分组） |  |
| PFG | 信安金融 | （未分组） |  |
| PLAB | 福尼克斯 | （未分组） |  |
| POET | POET Technologies | （未分组） |  |
| PRU | 保德信金融 | （未分组） |  |
| PUK | 英国保诚 | （未分组） |  |
| RGA | 美国再保险集团 | （未分组） |  |
| RJF | 瑞杰金融 | （未分组） |  |
| ROP | 儒博实业 | （未分组） |  |
| RZLV | Rezolve AI | （未分组） |  |
| SES | SES AI Corp | （未分组） |  |
| SLF | 永明金融 | （未分组） |  |
| SNA | 实耐宝 | （未分组） |  |
| SNX | 新聚思 | （未分组） |  |
| STT | 道富银行 | （未分组） |  |
| SWK | 美国史丹利公司 | （未分组） |  |
| SYM | Symbotic | （未分组） |  |
| TEAM | Atlassian | （未分组） |  |
| TROW | 普信集团 | （未分组） |  |
| TTC | 托罗配件 | （未分组） |  |
| TYL | 泰勒科技 | （未分组） |  |
| US30Y | 美国30年期国债收益率 | （未分组） |  |
| USAR | USA Rare Earth | （未分组） |  |
| VECO | 维易科精密仪器 | （未分组） | ✓ |
| WMS | Advanced Drainage | （未分组） |  |
| WRB | WR柏克利 | （未分组） |  |
| ZBRA | 斑马技术 | （未分组） |  |
