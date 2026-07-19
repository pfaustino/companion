import aiohttp
import urllib.parse
import re
import html
import subprocess
import os

WORKSPACE_DIR = os.path.abspath(os.path.dirname(__file__))

def safe_resolve(filepath):
    # Clean and resolve path relative to workspace
    clean_path = filepath.strip().replace("\\", "/")
    resolved = os.path.abspath(os.path.join(WORKSPACE_DIR, clean_path))
    if not resolved.startswith(WORKSPACE_DIR):
        raise Exception("Access denied: Path must be inside the companion workspace.")
    return resolved

async def web_search(query):
    url = "https://html.duckduckgo.com/html/"
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, data={"q": query}, headers=headers) as resp:
                if resp.status != 200:
                    return f"Error: DuckDuckGo search failed with status {resp.status}"
                html_content = await resp.text()
        
        result_blocks = re.findall(r'<div class="links_main links_deep result__body">(.*?)<div class="clear"></div>', html_content, re.DOTALL)
        
        results = []
        for block in result_blocks[:8]:  # Limit to top 8 results
            title_match = re.search(r'<a rel="nofollow" class="result__a" href="([^"]+)">(.*?)</a>', block, re.DOTALL)
            snippet_match = re.search(r'<a class="result__snippet"[^>]*>(.*?)</a>', block, re.DOTALL)
            
            if title_match:
                result_url = title_match.group(1)
                result_title = re.sub(r'<[^>]+>', '', title_match.group(2)).strip()
                result_title = html.unescape(result_title)
                
                result_snippet = ""
                if snippet_match:
                    result_snippet = re.sub(r'<[^>]+>', '', snippet_match.group(1)).strip()
                    result_snippet = html.unescape(result_snippet)
                
                results.append(f"Title: {result_title}\nURL: {result_url}\nSnippet: {result_snippet}\n---")
                
        if not results:
            return "No search results found."
        return "\n".join(results)
        
    except Exception as e:
        return f"Error during search: {e}"

async def web_fetch(url):
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, timeout=10) as resp:
                if resp.status != 200:
                    return f"Error: Fetch failed with status {resp.status}"
                raw_html = await resp.text()
                
        # Strip script, style, comment blocks
        text = re.sub(r'<script.*?>.*?</script>', ' ', raw_html, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r'<style.*?>.*?</style>', ' ', text, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r'<!--.*?-->', ' ', text, flags=re.DOTALL)
        text = re.sub(r'<[^>]+>', ' ', text)
        
        # Normalize spaces
        text = re.sub(r'\s+', ' ', text).strip()
        text = html.unescape(text)
        
        # Truncate to avoid context limit
        if len(text) > 4000:
            text = text[:4000] + "\n... (Content truncated due to length) ..."
        return text
        
    except Exception as e:
        return f"Error during fetch: {e}"

def file_write(filepath, content):
    try:
        target = safe_resolve(filepath)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            f.write(content)
        return f"Successfully wrote content to {filepath}"
    except Exception as e:
        return f"Error writing file: {e}"

def file_read(filepath):
    try:
        target = safe_resolve(filepath)
        if not os.path.exists(target):
            return f"Error: File {filepath} does not exist."
        with open(target, "r", encoding="utf-8") as f:
            content = f.read()
        return content
    except Exception as e:
        return f"Error reading file: {e}"

def run_command(command):
    try:
        result = subprocess.run(
            command,
            shell=True,
            cwd=WORKSPACE_DIR,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30
        )
        output = result.stdout
        if result.stderr:
            output += f"\nErrors:\n{result.stderr}"
        return output if output.strip() else "[Command completed with no output]"
    except subprocess.TimeoutExpired:
        return "Error: Command execution timed out after 30 seconds."
    except Exception as e:
        return f"Error running command: {e}"
