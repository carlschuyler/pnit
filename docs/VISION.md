Personal News and Information Trove

Vision

Build a personal news intelligence platform that collects information from many different sources, normalizes it into a common format, enriches it with AI, and presents stories according to my own ranking criteria rather than an engagement algorithm.

Unlike Google News, the goal is not to maximize clicks. The goal is to maximize signal, learning, and discovery.

⸻

Guiding Principles

* Prefer structured data over scraping.
* Normalize everything into a common document model.
* Treat every source equally once ingested.
* Build a search engine rather than a feed reader.
* Deduplicate aggressively.
* Make ranking configurable.
* Use AI primarily for enrichment, not generation.

⸻

High-Level Architecture

               Sources
      -------------------------
      RSS
      APIs
      Reddit
      Usenet
      Government
      Blogs
      Podcasts
      YouTube
      Academic papers
            |
            v
      Ingestion Pipeline
            |
            v
      Normalization Layer
            |
            v
      Deduplication
            |
            v
      AI Enrichment
            |
            v
      Search Index
            |
            v
        Ranking Engine
            |
            v
           React UI

⸻

Phase 1 – Sources

The first milestone should avoid web scraping entirely.

RSS

Examples:

* Reuters
* BBC
* NPR
* Ars Technica
* LWN
* Slashdot
* ScienceDaily
* NASA
* CISA
* White House
* Independent blogs
* Substack feeds

Advantages:

* No authentication
* Stable
* XML
* Incremental updates

⸻

Reddit

Interesting for:

* breaking news
* technical communities
* discussion
* discovering stories before mainstream media

Possible subreddits:

* r/news
* r/worldnews
* r/technology
* r/programming
* r/MachineLearning
* r/LocalLLaMA
* r/security
* r/sysadmin

⸻

Hacker News

Provides:

* stories
* comments
* scores
* discussion

⸻

GitHub

Useful signals:

* releases
* security advisories
* trending repositories
* issues

⸻

Government Data

Excellent original sources.

Examples:

* SEC
* FDA
* NOAA
* NASA
* NTSB
* FTC
* CISA
* CVE database

⸻

Academic Sources

* arXiv
* OpenAlex
* Crossref
* PubMed
* Semantic Scholar

⸻

Usenet

Access through NNTP rather than scraping.

Interesting primarily for technical discussion.

⸻

Sources to Avoid Initially

* Twitter/X
* Facebook
* LinkedIn
* Google News
* HTML scraping of newspaper sites

These all add maintenance cost and API restrictions.

⸻

MVP Source List

If starting tomorrow, I would implement only six connectors:

1. RSS
2. Reddit
3. Hacker News
4. GitHub
5. arXiv
6. CISA

This already provides:

* current events
* software
* AI research
* cybersecurity
* community discussion

⸻

Internal Document Model

Every connector should produce exactly the same object.

class Document {
    String id;
    Source source;
    SourceType sourceType;
    String title;
    String body;
    String author;
    Instant publishedAt;
    URI canonicalUrl;
    List<String> tags;
    String language;
    JsonNode rawPayload;
}

The rest of the pipeline should never need to know where the document originated.

⸻

Connector Interface

interface SourceConnector {
    Stream<Document> fetchSince(Instant lastSync);
}

Each connector remembers its own checkpoint and fetches only new content.

⸻

AI Enrichment

For each document, generate metadata such as:

* summary
* topics
* entities
* organizations
* people
* locations
* sentiment
* political leaning
* credibility estimate
* novelty score
* clickbait score
* technical depth
* language

Future additions:

* reading difficulty
* ideological diversity
* original reporting estimate

⸻

Deduplication

Instead of showing twenty copies of the same story:

CNN
Reuters
Fox
Yahoo
MSN
Business Insider

Collapse them into:

Fed Leaves Rates Unchanged
26 sources
Original reporting:
Reuters
Also covered by:
CNN
Fox
Bloomberg
AP
...

⸻

Ranking

Rather than ranking by popularity, score stories using factors such as:

* originality
* importance
* novelty
* learning value
* credibility
* technical depth
* personal interests
* geographic relevance

Possible penalties:

* outrage bait
* celebrity gossip
* duplicate reporting
* extremely short articles

⸻

Search

The search engine should support rich queries.

Examples:

topic:AI
company:Nvidia
country:Estonia
published>2026-01-01
originalReporting:true
duplicateCount>10

⸻

Story Graph

One of the long-term goals is replacing a feed with a graph.

Example:

Fed Leaves Rates Unchanged
        |
        +-- Treasury yields
        |
        +-- Mortgage rates
        |
        +-- Inflation
        |
        +-- Stock market
        |
        +-- Housing

Rather than reading isolated articles, the user explores relationships.

⸻

Technology Stack

Backend

* Spring Boot
* Java or Kotlin
* PostgreSQL
* OpenSearch

Workers

* Python
* Playwright (only when absolutely necessary)
* LangGraph

Frontend

* React
* TanStack Query
* Tailwind CSS

AI

* local embedding model
* local classifier
* GPT-class models for advanced enrichment

⸻

Design Philosophy

The goal is not to build another RSS reader.

The goal is to build a personal knowledge engine that:

* finds important information
* removes duplicates
* adds context
* surfaces relationships
* ranks information according to my own definition of value

Every source becomes a normalized document.

Every document becomes enriched with metadata.

Every story becomes part of a searchable knowledge graph.