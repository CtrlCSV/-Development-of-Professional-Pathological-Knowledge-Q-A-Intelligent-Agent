# 文件名: server.py
from mcp.server.fastmcp import FastMCP
import httpx
from bs4 import BeautifulSoup
import urllib.parse
import asyncio
import xml.etree.ElementTree as ET 
import logging

# 初始化 MCP 服务实例
mcp = FastMCP("pathology_agent")

# 配置日志系统，输出至 stderr 以避免干扰 MCP stdio 协议
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# --- 基础设施：客户端指纹仿真 ---
# 模拟现代桌面浏览器行为，规避基础的反爬虫拦截
GLOBAL_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://www.bing.com/",
    "Sec-Ch-Ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"Windows"',
}

# --- 模块一：PubMed 异步数据采集 ---
async def fetch_pubmed(keyword: str, client: httpx.AsyncClient) -> str:
    """
    通过 NCBI E-utilities API 异步获取文献摘要。
    采用 ESearch -> EFetch 两阶段策略。
    """
    if not keyword: return "No English keyword provided."
    
    # 1. ESearch: 获取相关性最高的文献 ID
    esearch_url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
    term = f"{keyword}[Title/Abstract]"  # 限定检索域以提高精度
    
    try:
        logger.info(f"[PubMed] Searching ID for: {keyword}")
        resp_search = await client.get(
            esearch_url, 
            params={"db": "pubmed", "term": term, "retmode": "json", "retmax": "3", "sort": "relevance"},
            headers=GLOBAL_HEADERS,
            timeout=15.0
        )
        
        if resp_search.status_code != 200:
            return f"PubMed API Error: {resp_search.status_code}"
            
        id_list = resp_search.json().get("esearchresult", {}).get("idlist", [])
        if not id_list:
            return f"PubMed: No papers found for '{keyword}'."

        # 2. EFetch: 获取 XML 格式的详细摘要
        efetch_url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
        logger.info(f"[PubMed] Fetching Abstracts for {len(id_list)} items...")
        
        resp_fetch = await client.get(
            efetch_url, 
            params={"db": "pubmed", "id": ",".join(id_list), "retmode": "xml", "rettype": "abstract"},
            headers=GLOBAL_HEADERS,
            timeout=20.0
        )
        
        # 3. 数据清洗与 XML 解析
        root = ET.fromstring(resp_fetch.text)
        results = [f"### [Source: PubMed] (Query: {keyword})"]
        
        for article in root.findall(".//PubmedArticle"):
            try:
                title = article.findtext(".//ArticleTitle", default="No Title")
                # 提取并拼接所有段落的摘要文本
                abstract_texts = article.findall(".//AbstractText")
                full_abstract = " ".join([t.text for t in abstract_texts if t.text]) if abstract_texts else "No Abstract."
                
                # 文本截断以防止 Token 溢出
                if len(full_abstract) > 600: full_abstract = full_abstract[:600] + "..."
                
                results.append(f"- **Title**: {title}\n  **Abstract**: {full_abstract}\n")
            except Exception:
                continue 
        
        return "\n".join(results)

    except Exception as e:
        logger.error(f"PubMed Error: {e}")
        return f"### [PubMed Error]\nSystem exception: {str(e)}"

# --- 模块二：中文权威源透视检索 ---
async def fetch_cn_medical(keyword: str, client: httpx.AsyncClient) -> str:
    """
    利用 Bing 国际版的高连通性，配合 Site-Specific 语法锁定权威医学域。
    只抓取搜索结果摘要(Snippet)，实现无接触式数据获取。
    """
    if not keyword: return "No Chinese keyword provided."

    try:
        logger.info(f"[CN-Search] Targeting Authoritative Sites for: {keyword}")
        
        # 构建权威白名单过滤网
        # 覆盖：默克诊疗手册(MSD)、百度百科、维基百科、丁香园
        sites = "(site:msdmanuals.cn OR site:baike.baidu.com OR site:zh.wikipedia.org OR site:dxy.cn)"
        final_query = f"{keyword} {sites}"
        
        # 使用 Bing 国际版接口
        url = f"https://www.bing.com/search?q={urllib.parse.quote_plus(final_query)}"
        
        # 增加随机延迟，模拟人类操作节奏
        await asyncio.sleep(0.5)
        
        response = await client.get(url, headers=GLOBAL_HEADERS, follow_redirects=True, timeout=20.0)
        
        if response.status_code != 200:
            return f"[Error] Search engine returned status {response.status_code}"

        # HTML 解析
        soup = BeautifulSoup(response.text, 'html.parser')
        results_list = soup.select("#b_results > li.b_algo") # Bing 标准结果容器
        
        if not results_list:
            return f"CN Source: No authoritative results found."

        output = [f"### [Source: Authoritative Chinese Medical Sites]"]
        
        count = 0
        for item in results_list:
            if count >= 3: break
            
            try:
                title_node = item.select_one("h2 a")
                if not title_node: continue
                
                title = title_node.get_text(strip=True)
                link = title_node.get('href', '')
                
                # 智能提取摘要：尝试多个可能的 CSS Selector
                snippet_node = item.select_one(".b_caption p") or item.select_one(".b_snippet")
                snippet = snippet_node.get_text(strip=True) if snippet_node else ""
                
                # 过滤无效短文本
                if len(snippet) < 15: continue
                
                # 来源归因
                source_label = "Unknown"
                if "msdmanuals" in link: source_label = "默克诊疗手册 (MSD)"
                elif "baidu" in link: source_label = "百度百科"
                elif "wikipedia" in link: source_label = "Wikipedia"
                elif "dxy" in link: source_label = "丁香园"

                output.append(f"- **来源**: {source_label}\n  **标题**: {title}\n  **摘要**: {snippet}\n  **链接**: {link}")
                count += 1
            except Exception:
                continue
        
        return "\n".join(output)

    except Exception as e:
        logger.error(f"CN Search Error: {e}")
        return f"### [CN Source Critical Error]\n{str(e)}"

# --- 模块三：MCP 统一入口 ---
@mcp.tool()
async def search_pathology_combined(keyword_en: str, keyword_zh: str) -> str:
    """
    Performs a concurrent dual-channel search for pathology data.
    
    Args:
        keyword_en: English medical term (e.g. "Adrenal Cortex")
        keyword_zh: Chinese medical term (e.g. "肾上腺皮质")
    """
    # 输入预处理：清洗 Agent 可能产生的冗余描述词
    clean_en = keyword_en.replace("definition", "").strip()
    clean_zh = keyword_zh.replace("医学定义", "").replace("是什么", "").strip()

    # 初始化异步会话上下文
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True, http2=True) as client:
        # 并行调度任务
        task_en = fetch_pubmed(clean_en, client)
        task_zh = fetch_cn_medical(clean_zh, client)
        
        # 等待所有任务完成
        results = await asyncio.gather(task_en, task_zh)
        
    final_output = f"=== Combined Search Results ===\n"
    final_output += results[0] 
    final_output += "\n" + "="*30 + "\n"
    final_output += results[1] 

    return final_output

if __name__ == "__main__":
    # 使用标准输入输出 (stdio) 协议启动，适配 Claude Desktop
    mcp.run()