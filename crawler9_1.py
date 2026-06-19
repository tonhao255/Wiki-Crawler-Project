import requests
from lxml import html
from urllib.parse import quote, unquote
from threading import Thread, Event, Lock, active_count
from queue import Queue, Empty
import manyterm

import networkx as nx
import time

from pathlib import Path

from termcolor import colored as cl

# Innit

START_PAGE = "/wiki/Republic"
MAX_DEPTH = 3
LINK_FRACTION = 0.1
NUM_WORKERS = 10

rate_delay = 0.27
next_request_time = 0
rate_lock = Lock()
total_reqs = 0
start_time = time.perf_counter()

stop_event = Event()

request_queue = Queue()
result_queue = Queue()

monitor_ms = 0.0
monitor_lock = Lock()

# workers_lock = Lock()

output_dir = Path(f"graph_files/{Path(__file__).stem}")
output_dir.mkdir(exist_ok=True, parents=True)

i = 1
while True:
    save_file = output_dir / f"wiki_graph_({i}).gexf"

    if not Path(save_file).exists():
        break

    i += 1

G = nx.DiGraph()
visited = set()

session = requests.Session()

session.headers.update({
    "User-Agent": "WikiGraphProject/1.8 (educational project) (rf.antonio2007@gmail.com)"
})

STOP_IDS = { # Section titles that are excluded
    "See_also",
    "References",
    "Notes",
    "Further_reading",
    "External_links",
    "Bibliography"
}

banned_keys = [ # URLs containing any of those will be discarded
    "#",
    "(disambiguation)",
    "(identifier)",
    "List_of",
    "Glossary_of",
    "Index_of",
    "Outline_of"
]

def url_into_name(url): # Partial URL
    name = unquote(url.split("/wiki/")[1].replace("_", " "))

    return name

def is_valid(href): # href <- Partial URL ("/wiki/" and onwards)
    if not href.startswith("/wiki/"):
        return False

    for key in banned_keys:
        if key in href:
            return False
        
    if ":_" not in href and ":" in href:
        return False

    return True

def worker(worker_id):

    global rate_delay, next_request_time, total_reqs

    while not stop_event.is_set():
        with rate_lock:
            now = time.perf_counter()

            if next_request_time > now:
                wait = next_request_time - now
            else:
                wait = 0
                next_request_time = now + rate_delay

        if wait:
            time.sleep(wait)
            continue

        try:
            
            page = request_queue.get(timeout=0.1)

        except Empty:
            continue

        url = "https://en.wikipedia.org" + page

        time_start = time.perf_counter()

        status = "OK"
        total_reqs += 1

        try:
            response = session.get(url, timeout=10)

            try:            
                response.raise_for_status()

                time_finish = time.perf_counter()
                load_time = time_finish - time_start

                answer = response.text

            except Exception as e:
                print(cl(f"Error at worker N°{worker_id}, page {page}: {e}", "white", "on_light_red"))

                retry = response.headers.get("Retry-After")

                if retry:
                    with rate_lock:
                        retry = float(retry)
                        next_request_time = max(
                            next_request_time,
                            time.perf_counter() + retry
                        )

                status = "ERROR"
                load_time = 0
                answer = ""
                
        except Exception as e:
            print(cl(f"Error at worker N°{worker_id}, page {page}: {e}", "white", "on_light_red"))

            status = "ERROR"
            load_time = 0
            answer = ""

        result_queue.put( (page, status, answer, load_time) )

        request_queue.task_done()

workers = []

for i in range(NUM_WORKERS):

    t = Thread(
        target=worker,
        args=(i + 1,),
        daemon=True
    )

    t.start()

    workers.append(t)

def monitor():
    global monitor_ms

    monitor_term = manyterm.Terminal()

    last_n = 0.0
    net_ms = 0.0

    while not stop_event.is_set():
        time.sleep(1)

        with monitor_lock:
            print(cl(f"expected wait: {monitor_ms:.2f}ms", "dark_grey"))
            m_ms = monitor_ms
            monitor_ms = 0

        n = m_ms - 1000
        net_ms += n
        
        m = n%1000

        if m < 250:
            char = "░"
        elif m < 500:
            char = "▒"
        elif m < 750:
            char = "▓"
        else:
            char = "█"

        elapsed = round(time.perf_counter() - start_time)
        monitor_term.print(cl(f"{(elapsed // 60):02}:{(elapsed % 60):02} ", "dark_grey"), end="")

        if n >= 0:
            l = round(n/500)
            monitor_term.print(cl(f"  {('█' * (l - 1)) + char}", "light_blue"), end="")
        else:
            l = round(-n/500)
            monitor_term.print(cl(f"{' ' * (2 - l)}{char + ('█' * (l - 1))}", "light_blue"), end="")
        
        # monitor_term.print(cl(f" {n:.2f}", "light_blue") + cl(f" {(n - last_n):.2f}", "light_cyan") + cl(f" {int(net_ms // 60000)}:{(net_ms/1000):.2f} saved", "light_green"))
        monitor_term.print(cl(f" {n:.2f}", "light_blue") + cl(f" {(n - last_n):.2f}", "light_cyan") + cl(f" {(net_ms):.2f} | {int(net_ms // 60000)}:{((net_ms/1000)%60):05.2f} saved", "light_green") + " " + cl(total_reqs, "dark_grey"))

        last_n = n

# m = Thread(target=monitor, daemon=True)
# m.start()

def get_links(answer, depth): # page <- Partial URL

    tree = html.fromstring(answer)

    # Extracting the True Title through element inside <head>
    canonical = tree.xpath('//link[@rel="canonical"]/@href')
    if canonical:
        true_title = "/wiki/" + canonical[0].split("/wiki/")[1]

    if true_title in visited: # IMPORTANT
        return [], true_title

    # Selecting body of the page
    content = tree.xpath(
        '//div[contains(@class,"mw-body-content")]'
        '//div[contains(@class,"mw-parser-output")]/*'
    )

    old_links = []
    new_links = []
    end = False

    for child in content:

        # Stopping search after encountering an excluded section title (i.e. References)
        classes = child.get("class", "").split()
        if "mw-heading" in classes:
            for i in STOP_IDS:
                if child.xpath(f'.//*[@id="{i}"]'):
                    end = True
        if "sidebar" in classes:
            continue

        if end:
            break

        # Extracts links from the current element's children
        for href in child.xpath('.//a/@href'):

            if is_valid(href):
                if href in visited:
                    old_links.append(href)
                elif depth < MAX_DEPTH:
                    new_links.append(href)

    links = old_links + new_links[:round(len(new_links)*LINK_FRACTION)]

    return links, true_title

def crawl(start_page):

    global monitor_ms

    pending_layer = {}
    next_layer = {start_page:set()}

    depth = 0
    save_i = 1

    while depth <= MAX_DEPTH:

        pending_layer = dict(next_layer)

        num_of_pages = 0
        for i in pending_layer:
            if i not in visited:
                num_of_pages += 1
                request_queue.put(i)
        lgt = len(str(num_of_pages))

        next_layer = {}

        count = 0
        processed = 0

        print(f"\n=== DEPTH {depth} ===")
        print(f"pages: {num_of_pages}")

        for page in [key for key in pending_layer if key in visited]:
            for i in pending_layer[page]:
                    if page not in G.nodes:
                        G.add_node(page, label=url_into_name(page), depth=depth)
                    G.add_edge(i, page)

        while processed < num_of_pages:
            try:
                page, status, answer, load_time = result_queue.get(timeout=0.1)

                if status == "ERROR":
                    request_queue.put(page)
                    print(cl(f"ERROR: {page}", "white", "on_light_red"))
                    continue
                
                count += 1
                processed += 1

                links, true_title = get_links(answer, depth)

                name, true_name = url_into_name(page), url_into_name(true_title)

                if not is_valid(true_title):
                    print(cl(("0" * (lgt - len(str(count))) + str(count) + " " + name), "light_red"), cl(f"{(load_time * 1000):.2f}ms", "light_blue"))
                    print(cl(f"└> {true_name}", "light_red"))
                    pending_layer.pop(page, None)
                    continue

                elif true_title != page:
                    print(cl(("0" * (lgt - len(str(count))) + str(count) + " " + name), "light_yellow"), cl(f"{(load_time * 1000):.2f}ms", "light_blue"))
                    print(cl(f"└> {true_name}", "light_yellow"), end="")
                    if true_title in pending_layer:
                        print(cl(f" Merge", "light_magenta"))
                        pending_layer[true_title] = pending_layer[true_title] | pending_layer[page]
                    else:
                        print()
                        pending_layer[true_title] = pending_layer[page]
                    pending_layer.pop(page, None)
                
                else:
                    print(("0" * (lgt - len(str(count))) + str(count)), true_name, cl(f"{(load_time * 1000):.2f}ms", "light_blue"))

                if true_title not in visited:
                    for link in links:
                        if link not in next_layer:
                            next_layer[link] = set()
                        next_layer[link].add(true_title)
                
                visited.add(true_title)

                for i in pending_layer[true_title]:
                    if true_title not in G.nodes:
                        G.add_node(true_title, label=true_name, depth=depth)
                    G.add_edge(i, true_title)

                with monitor_lock:
                    monitor_ms += float(load_time * 1000)

                if save_i % 100 == 0:
                    nx.write_gexf(G, save_file)
                    print(cl("Saved", "light_green"))
                save_i += 1

            except Empty:
                pass
            # except Exception as e:
            #     print(cl(f"Error at {page}: {e}", "white", "on_light_red"))

        depth += 1

    if next_layer:
        for k, v in next_layer.items():
            for i in v:
                G.add_edge(i, k)

# G.add_node(START_PAGE, label=url_into_name(START_PAGE), depth=0)

crawl(START_PAGE)

stop_event.set()

for t in workers:
    t.join(timeout=1)

nx.write_gexf(G, save_file)

print("\nFinalizado!")
print(f"Nós: {len(G.nodes)}")
print(f"Arestas: {len(G.edges)}")

n = input("Digite enter para finalizar: ")