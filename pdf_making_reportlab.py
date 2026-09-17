from playwright.sync_api import sync_playwright

def html_to_pdf(html_content, output_pdf):
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        
        # HTML content load kora
        page.set_content(html_content)
        
        # PDF generate kora
        page.pdf(path=output_pdf, format="A4", print_background=True)
        browser.close()
        print(f"✓ PDF saved: {output_pdf}")

# HTML file read kora
with open("C:\\Automation_project\\pdf_manipulation\\card.html", "r", encoding="utf-8") as f:
    html_data = f.read()

# Dynamic Data injection (optional, example niche dekhabo)
html_data = html_data.replace("Your Name Here", "Farhan Hossain")
html_data = html_data.replace("200000", "2007012")

html_to_pdf(html_data, "student_card.pdf")