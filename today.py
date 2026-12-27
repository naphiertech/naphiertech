import datetime
from dateutil import relativedelta
import requests
import os
from lxml import etree
import time
import hashlib

# Update this to your exact birthday (YYYY, M, D) for the Uptime line
BIRTHDAY = datetime.datetime(2005, 1, 1)

# Fine-grained personal access token (optional — falls back to GITHUB_TOKEN for public repos):
# Account permissions: read:Followers, read:Starring, read:Watching
# Repository permissions: read:Commit statuses, read:Contents, read:Metadata
USING_PAT = bool(os.environ.get('ACCESS_TOKEN'))
TOKEN = os.environ.get('ACCESS_TOKEN') or os.environ.get('GITHUB_TOKEN', '')
HEADERS = {'authorization': 'bearer ' + TOKEN}
USER_NAME = os.environ.get('USER_NAME', 'naphiertech')
QUERY_COUNT = {
    'user_getter': 0,
    'follower_getter': 0,
    'graph_repos_stars': 0,
    'recursive_loc': 0,
    'graph_commits': 0,
    'loc_query': 0,
}
OWNER_ID = None


def daily_readme(birthday):
    """Returns elapsed time since birthday, e.g. '21 years, 3 months, 12 days'."""
    diff = relativedelta.relativedelta(datetime.datetime.today(), birthday)
    return '{} {}, {} {}, {} {}{}'.format(
        diff.years, 'year' + format_plural(diff.years),
        diff.months, 'month' + format_plural(diff.months),
        diff.days, 'day' + format_plural(diff.days),
        ' 🎂' if (diff.months == 0 and diff.days == 0) else '',
    )


def format_plural(unit):
    return 's' if unit != 1 else ''


def simple_request(func_name, query, variables):
    request = requests.post(
        'https://api.github.com/graphql',
        json={'query': query, 'variables': variables},
        headers=HEADERS,
        timeout=30,
    )
    if request.status_code == 200:
        payload = request.json()
        if 'errors' in payload:
            raise Exception(func_name, 'GraphQL errors:', payload['errors'], QUERY_COUNT)
        return request
    raise Exception(func_name, 'failed with', request.status_code, request.text, QUERY_COUNT)


def graph_commits(start_date, end_date):
    query_count('graph_commits')
    query = '''
    query($start_date: DateTime!, $end_date: DateTime!, $login: String!) {
        user(login: $login) {
            contributionsCollection(from: $start_date, to: $end_date) {
                contributionCalendar {
                    totalContributions
                }
            }
        }
    }'''
    variables = {'start_date': start_date, 'end_date': end_date, 'login': USER_NAME}
    request = simple_request(graph_commits.__name__, query, variables)
    return int(request.json()['data']['user']['contributionsCollection']['contributionCalendar']['totalContributions'])


def graph_repos_stars(count_type, owner_affiliation, cursor=None, total_stars=0):
    query_count('graph_repos_stars')
    privacy_arg = '' if USING_PAT else ', privacy: PUBLIC'
    query = f'''
    query ($owner_affiliation: [RepositoryAffiliation], $login: String!, $cursor: String) {{
        user(login: $login) {{
            repositories(first: 100, after: $cursor, ownerAffiliations: $owner_affiliation{privacy_arg}) {{
                totalCount
                edges {{
                    node {{
                        ... on Repository {{
                            nameWithOwner
                            stargazers {{
                                totalCount
                            }}
                        }}
                    }}
                }}
                pageInfo {{
                    endCursor
                    hasNextPage
                }}
            }}
        }}
    }}'''
    variables = {'owner_affiliation': owner_affiliation, 'login': USER_NAME, 'cursor': cursor}
    request = simple_request(graph_repos_stars.__name__, query, variables)
    repos = request.json()['data']['user']['repositories']
    if count_type == 'repos':
        return repos['totalCount']
    if count_type == 'stars':
        total_stars += stars_counter(repos['edges'])
        if repos['pageInfo']['hasNextPage']:
            return graph_repos_stars('stars', owner_affiliation, repos['pageInfo']['endCursor'], total_stars)
        return total_stars
    raise ValueError(f'Unsupported count_type: {count_type}')


def recursive_loc(owner, repo_name, data, cache_comment, addition_total=0, deletion_total=0, my_commits=0, cursor=None):
    query_count('recursive_loc')
    query = '''
    query ($repo_name: String!, $owner: String!, $cursor: String) {
        repository(name: $repo_name, owner: $owner) {
            defaultBranchRef {
                target {
                    ... on Commit {
                        history(first: 100, after: $cursor) {
                            totalCount
                            edges {
                                node {
                                    ... on Commit {
                                        committedDate
                                    }
                                    author {
                                        user {
                                            id
                                        }
                                    }
                                    deletions
                                    additions
                                }
                            }
                            pageInfo {
                                endCursor
                                hasNextPage
                            }
                        }
                    }
                }
            }
        }
    }'''
    variables = {'repo_name': repo_name, 'owner': owner, 'cursor': cursor}
    request = requests.post(
        'https://api.github.com/graphql',
        json={'query': query, 'variables': variables},
        headers=HEADERS,
        timeout=30,
    )
    if request.status_code == 200:
        repo_data = (request.json().get('data') or {}).get('repository')
        default_branch = repo_data.get('defaultBranchRef') if repo_data else None
        if default_branch is not None:
            return loc_counter_one_repo(
                owner,
                repo_name,
                data,
                cache_comment,
                default_branch['target']['history'],
                addition_total,
                deletion_total,
                my_commits,
            )
        return 0, 0, 0
    force_close_file(data, cache_comment)
    if request.status_code == 403:
        raise Exception("Too many requests in a short amount of time! Hit GitHub anti-abuse limit.")
    raise Exception('recursive_loc() failed with', request.status_code, request.text, QUERY_COUNT)


def loc_counter_one_repo(owner, repo_name, data, cache_comment, history, addition_total, deletion_total, my_commits):
    for node in history['edges']:
        if node['node']['author']['user'] == OWNER_ID:
            my_commits += 1
            addition_total += node['node']['additions']
            deletion_total += node['node']['deletions']

    if history['edges'] == [] or not history['pageInfo']['hasNextPage']:
        return addition_total, deletion_total, my_commits
    return recursive_loc(
        owner,
        repo_name,
        data,
        cache_comment,
        addition_total,
        deletion_total,
        my_commits,
        history['pageInfo']['endCursor'],
    )


def loc_query(owner_affiliation, comment_size=0, force_cache=False, cursor=None, edges=None):
    if edges is None:
        edges = []
    query_count('loc_query')
    privacy_arg = '' if USING_PAT else ', privacy: PUBLIC'
    query = f'''
    query ($owner_affiliation: [RepositoryAffiliation], $login: String!, $cursor: String) {{
        user(login: $login) {{
            repositories(first: 60, after: $cursor, ownerAffiliations: $owner_affiliation{privacy_arg}) {{
                edges {{
                    node {{
                        ... on Repository {{
                            nameWithOwner
                            defaultBranchRef {{
                                target {{
                                    ... on Commit {{
                                        history {{
                                            totalCount
                                        }}
                                    }}
                                }}
                            }}
                        }}
                    }}
                }}
                pageInfo {{
                    endCursor
                    hasNextPage
                }}
            }}
        }}
    }}'''
    variables = {'owner_affiliation': owner_affiliation, 'login': USER_NAME, 'cursor': cursor}
    request = simple_request(loc_query.__name__, query, variables)
    repos = request.json()['data']['user']['repositories']
    if repos['pageInfo']['hasNextPage']:
        edges = edges + repos['edges']
        return loc_query(owner_affiliation, comment_size, force_cache, repos['pageInfo']['endCursor'], edges)
    return cache_builder(edges + repos['edges'], comment_size, force_cache)


def cache_builder(edges, comment_size, force_cache, loc_add=0, loc_del=0):
    os.makedirs('cache', exist_ok=True)
    cached = True
    filename = 'cache/' + hashlib.sha256(USER_NAME.encode('utf-8')).hexdigest() + '.txt'
    try:
        with open(filename, 'r', encoding='utf-8') as f:
            data = f.readlines()
    except FileNotFoundError:
        data = ['This line is a comment block. Write whatever you want here.\n' for _ in range(comment_size)]
        with open(filename, 'w', encoding='utf-8') as f:
            f.writelines(data)

    if len(data) - comment_size != len(edges) or force_cache:
        cached = False
        flush_cache(edges, filename, comment_size)
        with open(filename, 'r', encoding='utf-8') as f:
            data = f.readlines()

    cache_comment = data[:comment_size]
    data = data[comment_size:]
    for index in range(len(edges)):
        repo_hash, commit_count, *__ = data[index].split()
        if repo_hash == hashlib.sha256(edges[index]['node']['nameWithOwner'].encode('utf-8')).hexdigest():
            try:
                total_count = edges[index]['node']['defaultBranchRef']['target']['history']['totalCount']
                if int(commit_count) != total_count:
                    owner, repo_name = edges[index]['node']['nameWithOwner'].split('/')
                    loc = recursive_loc(owner, repo_name, data, cache_comment)
                    data[index] = f'{repo_hash} {total_count} {loc[2]} {loc[0]} {loc[1]}\n'
            except TypeError:
                data[index] = f'{repo_hash} 0 0 0 0\n'
    with open(filename, 'w', encoding='utf-8') as f:
        f.writelines(cache_comment)
        f.writelines(data)
    for line in data:
        loc = line.split()
        loc_add += int(loc[3])
        loc_del += int(loc[4])
    return [loc_add, loc_del, loc_add - loc_del, cached]


def flush_cache(edges, filename, comment_size):
    with open(filename, 'r', encoding='utf-8') as f:
        data = f.readlines()[:comment_size] if comment_size > 0 else []
    with open(filename, 'w', encoding='utf-8') as f:
        f.writelines(data)
        for node in edges:
            f.write(hashlib.sha256(node['node']['nameWithOwner'].encode('utf-8')).hexdigest() + ' 0 0 0 0\n')


def force_close_file(data, cache_comment):
    os.makedirs('cache', exist_ok=True)
    filename = 'cache/' + hashlib.sha256(USER_NAME.encode('utf-8')).hexdigest() + '.txt'
    with open(filename, 'w', encoding='utf-8') as f:
        f.writelines(cache_comment)
        f.writelines(data)
    print('Saved partial cache to', filename)


def stars_counter(data):
    return sum(node['node']['stargazers']['totalCount'] for node in data)


def format_value(value):
    return f'{value:,}' if isinstance(value, int) else str(value)


def svg_overwrite(filename, age_data, commit_data, star_data, repo_data, contrib_data, follower_data, loc_data):
    """Updates SVG elements while keeping every right-panel line strictly 60 chars wide."""
    tree = etree.parse(filename)
    root = tree.getroot()

    justify_format(root, 'age_data', age_data, 49)

    contrib_str = format_value(contrib_data)
    repo_target = max(1, 9 - len(contrib_str))
    justify_format(root, 'repo_data', repo_data, repo_target)
    find_and_replace(root, 'contrib_data', contrib_str)
    justify_format(root, 'star_data', star_data, 14)

    justify_format(root, 'commit_data', commit_data, 23)
    justify_format(root, 'follower_data', follower_data, 10)

    loc_add_str = format_value(loc_data[0])
    loc_del_str = format_value(loc_data[1])
    loc_net_str = format_value(loc_data[2])
    # Line fixed chars: ". Lines of Code on GitHub:" (26) + " ( " (3) + "++, " (4) + "-- )" (4) = 37 -> 23 chars left
    loc_gap = max(0, 23 - len(loc_add_str) - len(loc_del_str) - len(loc_net_str))
    loc_dots = {0: '', 1: ' ', 2: '. '}[loc_gap] if loc_gap <= 2 else f" {'.' * (loc_gap - 2)} "
    find_and_replace(root, 'loc_data', loc_net_str)
    find_and_replace(root, 'loc_data_dots', loc_dots)
    find_and_replace(root, 'loc_add', loc_add_str)
    find_and_replace(root, 'loc_del_dots', '')
    find_and_replace(root, 'loc_del', loc_del_str)

    tree.write(filename, encoding='utf-8', xml_declaration=True)


def justify_format(root, element_id, new_text, length=0):
    new_text = format_value(new_text)
    find_and_replace(root, element_id, new_text)
    just_len = max(0, length - len(new_text))
    if just_len <= 2:
        dot_string = {0: '', 1: ' ', 2: '. '}[just_len]
    else:
        dot_string = ' ' + ('.' * just_len) + ' '
    find_and_replace(root, f'{element_id}_dots', dot_string)


def find_and_replace(root, element_id, new_text):
    element = root.find(f".//*[@id='{element_id}']")
    if element is not None:
        element.text = new_text


def commit_counter(comment_size):
    filename = 'cache/' + hashlib.sha256(USER_NAME.encode('utf-8')).hexdigest() + '.txt'
    with open(filename, 'r', encoding='utf-8') as f:
        data = f.readlines()[comment_size:]
    return sum(int(line.split()[2]) for line in data)


def user_getter(username):
    query_count('user_getter')
    query = '''
    query($login: String!){
        user(login: $login) {
            id
            createdAt
        }
    }'''
    request = simple_request(user_getter.__name__, query, {'login': username})
    user = request.json()['data']['user']
    return {'id': user['id']}, user['createdAt']


def follower_getter(username):
    query_count('follower_getter')
    query = '''
    query($login: String!){
        user(login: $login) {
            followers {
                totalCount
            }
        }
    }'''
    request = simple_request(follower_getter.__name__, query, {'login': username})
    return int(request.json()['data']['user']['followers']['totalCount'])


def query_count(funct_id):
    QUERY_COUNT[funct_id] += 1


def perf_counter(funct, *args):
    start = time.perf_counter()
    funct_return = funct(*args)
    return funct_return, time.perf_counter() - start


def formatter(query_type, difference, funct_return=False, whitespace=0):
    print('{:<23}'.format('   ' + query_type + ':'), sep='', end='')
    if difference > 1:
        print('{:>12}'.format('%.4f' % difference + ' s '))
    else:
        print('{:>12}'.format('%.4f' % (difference * 1000) + ' ms'))
    if whitespace:
        return f"{'{:,}'.format(funct_return): <{whitespace}}"
    return funct_return


def rest_get(url):
    """GET GitHub REST API with token, falling back to unauthenticated public access if scoped token gets 403."""
    base_headers = {'Accept': 'application/vnd.github+json', 'User-Agent': f'{USER_NAME}-readme'}
    auth_headers = {**base_headers, **HEADERS} if TOKEN else base_headers
    for attempt in range(4):
        resp = requests.get(url, headers=auth_headers, timeout=30)
        if resp.status_code == 403 and auth_headers is not base_headers:
            auth_headers = base_headers
            continue
        if resp.status_code == 202 and attempt < 3:
            time.sleep(2)
            continue
        return resp
    return resp


def collect_public_rest_stats():
    """Fallback for GITHUB_TOKEN without a user PAT: computes public repo stats via REST API."""
    user_resp = rest_get(f'https://api.github.com/users/{USER_NAME}')
    user_resp.raise_for_status()
    user_json = user_resp.json()
    follower_data = int(user_json.get('followers', 0))

    repos = []
    page = 1
    while True:
        r = rest_get(f'https://api.github.com/users/{USER_NAME}/repos?per_page=100&type=owner&page={page}')
        r.raise_for_status()
        batch = r.json()
        if not batch:
            break
        repos.extend(batch)
        if len(batch) < 100:
            break
        page += 1

    repo_data = len(repos)
    contrib_data = repo_data
    star_data = sum(int(r.get('stargazers_count', 0)) for r in repos)

    loc_add, loc_del, commit_data = 0, 0, 0
    target_login = USER_NAME.lower()
    for repo in repos:
        if repo.get('fork') or repo.get('size', 0) == 0:
            continue
        full_name = repo['full_name']
        stats_resp = rest_get(f'https://api.github.com/repos/{full_name}/stats/contributors')
        if stats_resp.status_code != 200 or not stats_resp.text.strip():
            continue
        contributors = stats_resp.json()
        if not isinstance(contributors, list):
            continue
        for entry in contributors:
            author = entry.get('author') or {}
            if (author.get('login') or '').lower() == target_login:
                commit_data += int(entry.get('total', 0))
                for week in entry.get('weeks', []):
                    loc_add += int(week.get('a', 0))
                    loc_del += int(week.get('d', 0))

    return commit_data, star_data, repo_data, contrib_data, follower_data, [loc_add, loc_del, loc_add - loc_del]


if __name__ == '__main__':
    if not TOKEN:
        raise SystemExit('ACCESS_TOKEN or GITHUB_TOKEN environment variable is required.')
    print('Calculation times:')
    age_data, age_time = perf_counter(daily_readme, BIRTHDAY)
    formatter('age calculation', age_time)

    if USING_PAT:
        user_data, user_time = perf_counter(user_getter, USER_NAME)
        OWNER_ID, acc_date = user_data
        formatter('account data', user_time)
        affiliations = ['OWNER', 'COLLABORATOR', 'ORGANIZATION_MEMBER']
        total_loc, loc_time = perf_counter(loc_query, affiliations, 7)
        formatter('LOC (cached)', loc_time) if total_loc[-1] else formatter('LOC (no cache)', loc_time)
        commit_data, commit_time = perf_counter(commit_counter, 7)
        star_data, star_time = perf_counter(graph_repos_stars, 'stars', ['OWNER'])
        repo_data, repo_time = perf_counter(graph_repos_stars, 'repos', ['OWNER'])
        contrib_data, contrib_time = perf_counter(graph_repos_stars, 'repos', affiliations)
        follower_data, follower_time = perf_counter(follower_getter, USER_NAME)
        loc_totals = total_loc[:-1]
    else:
        print('   No ACCESS_TOKEN secret found; using public REST API fallback.')
        (commit_data, star_data, repo_data, contrib_data, follower_data, loc_totals), rest_time = perf_counter(
            collect_public_rest_stats
        )
        formatter('public REST stats', rest_time)

    svg_overwrite('dark_mode.svg', age_data, commit_data, star_data, repo_data, contrib_data, follower_data, loc_totals)
    svg_overwrite('light_mode.svg', age_data, commit_data, star_data, repo_data, contrib_data, follower_data, loc_totals)

    if USING_PAT:
        print('Total GitHub GraphQL API calls:', '{:>3}'.format(sum(QUERY_COUNT.values())))
        for funct_name, count in QUERY_COUNT.items():
            print('{:<28}'.format('   ' + funct_name + ':'), '{:>6}'.format(count))
