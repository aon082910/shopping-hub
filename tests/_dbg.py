import json
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sourcehub.util.browser import BrowserSession

API = "https://www.greetbuy.com/gateway/alibabaSDK/global/goods_list.php"
HOME = "https://www.greetbuy.com/"
body = {"LangMark": "en", "Currency": "USD", "imageId": "", "keyword": "phone case",
        "filter": "", "sort": "{}", "priceStart": "", "priceEnd": "",
        "beginPage": "1", "pageSize": "20"}

b = BrowserSession().start()
try:
    with b.page() as pg:
        pg.goto(HOME, wait_until="domcontentloaded", timeout=60000)
        b._assert_not_blocked(pg)
        pg.wait_for_timeout(3000)
        result = pg.evaluate(
            """async ([u, body]) => {
                const r = await fetch(u, {method: 'POST', credentials: 'include',
                    headers: {'Content-Type': 'application/x-www-form-urlencoded',
                              'Accept': 'application/json', 'Referer': 'https://www.greetbuy.com/'},
                    body: new URLSearchParams(body).toString()});
                return {status: r.status, text: (await r.text()).slice(0, 500)};
            }""", [API, body])
        print("status", result["status"])
        print(result["text"][:400])
finally:
    b.close()