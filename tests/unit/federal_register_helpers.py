"""Shared Federal Register test payloads."""


def page_payload(number="2026-00009", day="2026-12-17"):
    return {
        "count": 1,
        "results": [
            {
                "document_number": number,
                "title": "A title",
                "type": "Rule",
                "abstract": None,
                "html_url": "https://www.federalregister.gov/d/x",
                "pdf_url": None,
                "publication_date": day,
                "agencies": [],
            }
        ],
    }
