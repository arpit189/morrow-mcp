from morrow_mcp.routing import Route, detect
import pytest

@pytest.mark.parametrize("url,site,canonical", [
    ("https://www.instahyre.com/job-123456-backend-engineer-at-acme-bangalore/", "instahyre",
     "https://www.instahyre.com/job-123456-backend-engineer-at-acme-bangalore/"),
    ("https://cutshort.io/job/Backend-Engineer-Acme-ab12CD34", "cutshort",
     "https://cutshort.io/job/Backend-Engineer-Acme-ab12CD34"),
    ("https://www.hirist.tech/j/backend-engineer-1234567", "hirist",
     "https://www.hirist.tech/j/backend-engineer-1234567"),
    ("https://www.hirist.com/j/backend-engineer-1234567?ref=x", "hirist",
     "https://www.hirist.com/j/backend-engineer-1234567"),
    ("https://wellfound.com/jobs/3456789-backend-engineer", "wellfound",
     "https://wellfound.com/jobs/3456789-backend-engineer"),
    # normalisation
    ("https://cutshort.io/job/Backend-Engineer-Acme-ab12CD34/", "cutshort",
     "https://cutshort.io/job/Backend-Engineer-Acme-ab12CD34"),
    ("https://www.cutshort.io/job/Backend-Engineer-Acme-ab12CD34", "cutshort",
     "https://cutshort.io/job/Backend-Engineer-Acme-ab12CD34"),
    ("https://instahyre.com/job-123-x/", "instahyre", "https://www.instahyre.com/job-123-x/"),
    ("http://www.instahyre.com/job-123-x/", "instahyre", "https://www.instahyre.com/job-123-x/"),
    ("http://cutshort.io/job/Backend-Engineer-Acme-ab12CD34#top", "cutshort",
     "https://cutshort.io/job/Backend-Engineer-Acme-ab12CD34"),
    ("https://www.hirist.tech/j/Backend-1234567", "hirist", "https://www.hirist.tech/j/backend-1234567"),
    ("https://wellfound.com/company/acme/jobs/3456-x", "wellfound", "https://wellfound.com/jobs/3456-x"),
    ("https://www.wellfound.com/company/acme/jobs/3456-x/", "wellfound", "https://wellfound.com/jobs/3456-x/"),
])
def test_board_urls(url, site, canonical):
    assert detect(url) == Route("board", site, site, canonical)

def test_company_url_uses_startups_lane():
    url = "https://boards.greenhouse.io/acme/jobs/123"
    assert detect(url) == Route("company", "company", "startups", url)

def test_company_url_only_gets_https_and_trim():
    assert detect("  http://jobs.acme.com/Role/1?gh_jid=9  ") == Route(
        "company", "company", "startups", "https://jobs.acme.com/Role/1?gh_jid=9")

@pytest.mark.parametrize("url,label", [
    ("https://www.instahyre.com/candidate/opportunities/", "Instahyre"),
    ("https://blog.cutshort.io/x", "Cutshort"),
    ("https://www.hirist.tech/jobfeed", "Hirist"),
    ("https://wellfound.com/company/acme", "Wellfound"),
])
def test_board_host_not_job_page(url, label):
    with pytest.raises(ValueError, match=f"not a job page on {label}"):
        detect(url)

@pytest.mark.parametrize("url", ["ftp://x.com/job", "not a url"])
def test_rejected_non_http(url):
    with pytest.raises(ValueError, match="not an http"):
        detect(url)


COMPANY = "https://boards.greenhouse.io/acme/jobs/123"


@pytest.mark.parametrize("variant", [
    COMPANY + "#app",
    COMPANY + "?gh_src=abc",
    COMPANY + "?gh_src=abc#app",
    COMPANY + "?utm_source=linkedin&utm_medium=social&utm_campaign=x",
    COMPANY + "?UTM_Source=LinkedIn",
    COMPANY + "?source=LinkedIn&ref=feed&src=jobs&gclid=1&fbclid=2&lever-source=x",
    COMPANY + "?",
])
def test_company_url_drops_tracking_params_and_fragment(variant):
    assert detect(variant) == Route("company", "company", "startups", COMPANY)


def test_company_url_keeps_other_params_in_order():
    # Some ATSs put the job id in the query: those params stay, exactly as written.
    url = "https://jobs.acme.com/apply?utm_source=x&gh_jid=9&jobId=A%2F1&ref=y&lang=en#top"
    assert detect(url).url == "https://jobs.acme.com/apply?gh_jid=9&jobId=A%2F1&lang=en"
    assert detect("https://jobs.acme.com/apply?resource=1&sourced=2").url == \
        "https://jobs.acme.com/apply?resource=1&sourced=2"  # only whole names match
