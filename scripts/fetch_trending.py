#!/usr/bin/env python3
"""
GitTrending-Daily: 每日 GitHub Trending 中文日报
使用 GitHub Search API 获取热门仓库
"""

import hashlib
import json
import os
import re
import time
import requests
from datetime import datetime, timezone, timedelta
from pathlib import Path

BEIJING_TZ = timezone(timedelta(hours=8))

TRANSLATION_CACHE_PATH = Path('output/translation-cache.json')
TRANSLATION_CACHE_LIMIT = 200


class TranslationRateLimited(Exception):
    """翻译服务限流，本次运行不再请求它。"""

def _headers():
    """构造请求头；若存在 GITHUB_TOKEN 则鉴权（额度 5000/h，避免限流）"""
    h = {'Accept': 'application/vnd.github.v3+json'}
    token = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')
    if token:
        h['Authorization'] = f'Bearer {token}'
    else:
        print('[WARN] 未检测到 GITHUB_TOKEN，使用匿名额度（60/h，易被限流）')
    return h


def _has_chinese(text):
    """判断文本里是否已经有中文"""
    return bool(re.search(r'[\u4e00-\u9fff]', text))


def _translate_google(text):
    """用 Google 翻译的公开接口（不需要 key），失败返回 None"""
    try:
        resp = requests.get(
            'https://translate.googleapis.com/translate_a/single',
            params={'client': 'gtx', 'sl': 'auto', 'tl': 'zh-CN', 'dt': 't', 'q': text},
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        parts = [seg[0] for seg in data[0] if seg and seg[0]]
        result = ''.join(parts).strip()
        return result or None
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 429:
            raise TranslationRateLimited from exc
        print('[WARN] Google 翻译 HTTP 请求失败')
        return None
    except (requests.RequestException, ValueError, TypeError, IndexError, KeyError) as exc:
        print(f'[WARN] Google 翻译失败: {type(exc).__name__}')
        return None


def _translate_mymemory(text):
    """免费备用翻译（MyMemory），不需要 key；失败返回 None"""
    try:
        resp = requests.get(
            'https://api.mymemory.translated.net/get',
            params={'q': text, 'langpair': 'en|zh-CN'},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and str(data.get('responseStatus')) == '429':
            raise TranslationRateLimited
        payload = data.get('responseData') if isinstance(data, dict) else None
        translated = payload.get('translatedText') if isinstance(payload, dict) else None
        if isinstance(translated, str) and 'MYMEMORY WARNING' not in translated.upper():
            return translated.strip()
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 429:
            raise TranslationRateLimited from exc
        print('[WARN] MyMemory 翻译 HTTP 请求失败')
    except (requests.RequestException, ValueError) as exc:
        print(f'[WARN] MyMemory 翻译失败: {type(exc).__name__}')
    return None


def load_translation_cache(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        print('[WARN] 无法读取翻译缓存，本次从空缓存开始')
        return {}
    if not isinstance(data, dict):
        return {}
    valid = {
        name: item for name, item in data.items()
        if isinstance(item, dict)
        and isinstance(item.get('source_sha256'), str)
        and isinstance(item.get('translation'), str)
        and item['translation'].strip()
    }
    return dict(list(valid.items())[-TRANSLATION_CACHE_LIMIT:])


def save_translation_cache(path, cache):
    bounded = dict(list(cache.items())[-TRANSLATION_CACHE_LIMIT:])
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(bounded, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    tmp.replace(path)


def prepare_descriptions(repos, cache):
    """每个项目只生成一次展示描述，让 Markdown 和 JSON 使用同一结果。"""
    providers = [('Google', _translate_google), ('MyMemory', _translate_mymemory)]
    limited = set()
    counts = {'原文已是中文或为空': 0, '复用缓存': 0, '本次翻译': 0, '回退到原文': 0}

    for repo in repos:
        original = repo.get('description') or ''
        display = original
        if not original.strip() or _has_chinese(original):
            counts['原文已是中文或为空'] += 1
        else:
            name = repo['full_name']
            fingerprint = hashlib.sha256(original.encode('utf-8')).hexdigest()
            entry = cache.get(name)
            if entry and entry['source_sha256'] == fingerprint:
                display = entry['translation']
                cache[name] = cache.pop(name)  # 保留最近使用的译文
                counts['复用缓存'] += 1
            else:
                for provider, translate in providers:
                    if provider in limited:
                        continue
                    try:
                        translation = translate(original)
                    except TranslationRateLimited:
                        limited.add(provider)
                        print(f'[WARN] {provider} 返回 429，本次运行不再请求该服务')
                        continue
                    time.sleep(0.3)
                    if translation and translation.strip() != original.strip():
                        display = translation
                        cache.pop(name, None)
                        cache[name] = {'source_sha256': fingerprint, 'translation': display}
                        counts['本次翻译'] += 1
                        break
                else:
                    counts['回退到原文'] += 1

        repo['display_description'] = display
    return counts


def report_translation_counts(counts):
    summary = ' · '.join(f'{label}：{count}' for label, count in counts.items())
    print(f'[INFO] 翻译统计：{summary}')
    summary_path = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary_path:
        with open(summary_path, 'a', encoding='utf-8') as file:
            file.write(f'### 日报翻译\n\n{summary}\n\n')


def fetch_hot_repos():
    """从 GitHub API 获取高星仓库（模拟 Trending）"""
    all_repos = []

    # 动态计算日期范围：最近7天
    seven_days_ago = (datetime.now(BEIJING_TZ) - timedelta(days=7)).strftime('%Y-%m-%d')
    
    # 按不同时间段搜索热门仓库
    queries = [
        # 今日热门：最近7天创建的高增长项目
        f'created:>{seven_days_ago} stars:>50 sort:stars-desc',
        # 补充：最近14天的高星项目
        f'created:>{seven_days_ago} stars:>20 sort:stars-desc',
        # 补充搜索：最近更新的项目
        f'pushed:>{seven_days_ago} stars:>200 sort:stars-desc',
    ]

    headers = _headers()
    rate_limited = False

    for query in queries:
        try:
            url = f'https://api.github.com/search/repositories?q={requests.utils.quote(query)}&per_page=25'
            resp = requests.get(url, headers=headers, timeout=15)
            if resp.status_code == 403 or resp.status_code == 429:
                rate_limited = True
                print(f'[WARN] API 被限流或拒绝: HTTP {resp.status_code} — {resp.text[:200]}')
                continue
            if resp.status_code == 200:
                items = resp.json().get('items', [])
                for item in items:
                    all_repos.append({
                        'full_name': item['full_name'],
                        'author': item['owner']['login'],
                        'repo_name': item['name'],
                        'description': item.get('description', '') or '',
                        'lang': item.get('language', '') or '',
                        'stars': item['stargazers_count'],
                        'forks': item['forks_count'],
                        'open_issues': item['open_issues_count'],
                        'topics': item.get('topics', []),
                        'html_url': item['html_url'],
                        'created_at': item.get('created_at', ''),
                        'updated_at': item.get('updated_at', ''),
                    })
            else:
                print(f'[WARN] 搜索返回异常状态: HTTP {resp.status_code}')
        except Exception as e:
            print(f'[WARN] 搜索失败: {e}')

    if rate_limited and not all_repos:
        print('[ERROR] 所有 API 查询均被限流且无任何数据')

    # 去重（按 full_name）
    seen = set()
    unique = []
    for repo in all_repos:
        if repo['full_name'] not in seen:
            seen.add(repo['full_name'])
            unique.append(repo)

    # 按 star 数排序
    unique.sort(key=lambda r: r['stars'], reverse=True)
    return unique[:20]


def fetch_trending_from_web():
    """从网页抓取 Trending（备用方案）"""
    url = 'https://github.com/trending?since=daily'
    headers = {
        'User-Agent': ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
                       'AppleWebKit/537.36'),
        'Accept': 'text/html',
    }
    try:
        resp = requests.get(url, headers=headers, timeout=20)
        resp.raise_for_status()
    except Exception as e:
        print(f'[WARN] 网页抓取失败: {e}')
        return []

    # 从 Trending 页面提取仓库名（article.Box-row 内 <h2><a href="/owner/name">）
    import re
    repos = []
    matches = re.findall(
        r'<h2[^>]*class="[^"]*h3[^"]*"[^>]*>\s*<a[^>]*href="/([^/"?#]+/[^/"?#]+)"',
        resp.text,
    )
    if not matches:
        # 兜底：宽松匹配所有 /owner/name 链接
        matches = re.findall(r'href="/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)"', resp.text)

    blocked = ('login', 'signup', 'features', 'topics', 'collections',
               'sponsors', 'settings', 'organizations', 'about', 'pricing')

    seen = set()
    for m in matches:
        owner, _, name = m.partition('/')
        if not owner or not name or owner in blocked:
            continue
        if m not in seen:
            seen.add(m)
            repos.append({'full_name': m})

    return repos


def enrich_repos(repos):
    """补充仓库详细信息"""
    for repo in repos:
        full_name = repo.get('full_name', '')
        if not full_name:
            continue
        try:
            url = f'https://api.github.com/repos/{full_name}'
            resp = requests.get(url, headers=_headers(), timeout=10)
            if resp.status_code == 200:
                data = resp.json()
                repo['stars'] = data.get('stargazers_count', 0)
                repo['forks'] = data.get('forks_count', 0)
                repo['open_issues'] = data.get('open_issues_count', 0)
                repo['description'] = repo.get('description') or (data.get('description') or '')
                repo['lang'] = repo.get('lang') or (data.get('language') or '')
                repo['topics'] = data.get('topics', [])
                repo['html_url'] = data['html_url']
                repo['author'] = data['owner']['login']
                repo['repo_name'] = data['name']
            else:
                print(f'[WARN] 获取 {full_name} 详情失败: {resp.status_code}')
        except Exception as e:
            print(f'[WARN] 获取详情失败 {full_name}: {e}')

    # 过滤掉没有 star 的或者信息不完整的
    repos = [r for r in repos if r.get('stars', 0) > 0]
    repos.sort(key=lambda r: r['stars'], reverse=True)
    return repos[:20]


def generate_markdown(repos):
    """生成中文日报 Markdown"""
    now = datetime.now(BEIJING_TZ)
    date_str = now.strftime('%Y-%m-%d')
    weekday_map = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']
    weekday = weekday_map[now.weekday()]

    lines = []
    lines.append(f'# 📊 GitHub Trending 日报 — {date_str} ({weekday})\n')
    lines.append(f'> 每日自动更新 · 数据来源: [GitHub](https://github.com/trending)\n')
    lines.append('---\n')

    if not repos:
        lines.append('*今日暂无热门仓库数据*\n')
        return '\n'.join(lines)

    for i, repo in enumerate(repos, 1):
        full_name = repo.get('full_name', '?')
        desc = repo['display_description']
        lang = repo.get('lang', '')
        stars = repo.get('stars', 0)
        forks = repo.get('forks', 0)
        topics = repo.get('topics', [])
        url = repo.get('html_url', f'https://github.com/{full_name}')

        lines.append(f'### {i}. [{full_name}]({url})\n')
        if desc:
            lines.append(f'> {desc}\n')
        lines.append('')

        info_parts = []
        if lang:
            info_parts.append(f'🔤 **{lang}**')
        info_parts.append(f'⭐ **{stars:,}**')
        info_parts.append(f'🍴 **{forks:,}**')

        lines.append(f'{" · ".join(info_parts)}\n')

        if topics:
            topics_str = ' '.join([f'`{t}`' for t in topics[:6]])
            lines.append(f'🏷️ {topics_str}\n')
        lines.append('')

    lines.append('---\n')

    # 赞助区
    lines.append('## 🤝 支持这个项目\n')
    lines.append('如果这个日报对你有帮助，欢迎赞助支持持续开发！\n')
    lines.append('')
    lines.append(f'![支付宝赞赏码](assets/alipay_qr.jpg)\n')
    lines.append('')

    lines.append(f'*最后更新: {now.strftime("%Y-%m-%d %H:%M:%S")}*\n')

    return '\n'.join(lines)


def main():
    os.makedirs('output', exist_ok=True)
    os.makedirs('docs', exist_ok=True)

    print('[INFO] 开始获取热门仓库...')

    # 先用 API 搜索
    repos = fetch_hot_repos()

    # 如果 API 搜索没结果，尝试网页抓取
    if not repos:
        print('[INFO] API 搜索无结果，尝试网页抓取...')
        web_repos = fetch_trending_from_web()
        if web_repos:
            repos = enrich_repos(web_repos)

    print(f'[INFO] 获取到 {len(repos)} 个仓库')

    if not repos:
        # 数据源全部失败时，不要覆盖已发布的有效日报（避免静默退化）
        print('[ERROR] 未获取到任何数据，且撤回本次提交：不覆盖 output/latest.json 与 docs/index.md')
        raise SystemExit(1)

    cache = load_translation_cache(TRANSLATION_CACHE_PATH)
    translation_counts = prepare_descriptions(repos, cache)

    # 生成日报
    markdown = generate_markdown(repos)

    # 写入文件
    today = datetime.now(BEIJING_TZ).strftime('%Y-%m-%d')
    output_path = f'output/{today}.md'
    with open(output_path, 'w', encoding='utf-8') as f:
        f.write(markdown)
    print(f'[OK] 日报: {output_path}')

    # 写入 docs/index.md
    with open('docs/index.md', 'w', encoding='utf-8') as f:
        f.write(markdown)
    print('[OK] Pages: docs/index.md')

    # 写入 latest.json
    with open('output/latest.json', 'w', encoding='utf-8') as f:
        json.dump({
            'date': today,
            'count': len(repos),
            'repos': [{
                'name': r.get('full_name', ''),
                'url': r.get('html_url', ''),
                'description': r['display_description'],
                'language': r.get('lang', ''),
                'stars': r.get('stars', 0),
            } for r in repos]
        }, f, ensure_ascii=False, indent=2)
    print('[OK] JSON: output/latest.json')

    save_translation_cache(TRANSLATION_CACHE_PATH, cache)
    report_translation_counts(translation_counts)

    print('\n=== ✅ 完成 ===')


if __name__ == '__main__':
    main()
