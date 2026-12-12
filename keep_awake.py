"""Prajapati Cargo Movers ka Streamlit app jagaye rakhta hai (GitHub Actions se har 3 ghante chalta hai).
App so gaya ho to "Yes, get this app back up!" button dabata hai."""
import os, sys
from playwright.sync_api import sync_playwright

URL = os.environ.get("APP_URL", "https://prajapati-cargo-movers.streamlit.app/")

with sync_playwright() as p:
    b = p.chromium.launch()
    page = b.new_page()
    page.goto(URL, wait_until="domcontentloaded", timeout=90000)
    page.wait_for_timeout(8000)
    btn = page.get_by_role("button", name="Yes, get this app back up!")
    if btn.count():
        print("App so raha tha - jaga rahe hain...")
        btn.first.click()
        page.wait_for_timeout(60000)
    else:
        print("App pehle se jaag raha hai.")
    print("Title:", page.title())
    b.close()
sys.exit(0)
