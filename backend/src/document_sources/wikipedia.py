import logging
import re
from langchain_core.documents import Document
import wikipedia
wikipedia.set_user_agent("llm-graph-builder/1.0")

# from langchain_community.document_loaders import WikipediaLoader
from requests.exceptions import JSONDecodeError
from src.shared.llm_graph_builder_exception import LLMGraphBuilderException

logger = logging.getLogger(__name__)
_WIKI_LANG_RE = re.compile(r"^[a-z]{2,3}(-[a-z]{2,8})?$")

def get_documents_from_wikipedia(wiki_query: str, language: str):
    """
    Loads documents from Wikipedia for a given query and language.

    Args:
        wiki_query (str): The Wikipedia search query.
        language (str): The language code for Wikipedia.

    Returns:
        tuple: (file_name, list of Document objects)

    Raises:
        LLMGraphBuilderException: If the Wikipedia query fails.
    """
    try:
        language = (language or "en").strip().lower()
        if not _WIKI_LANG_RE.fullmatch(language):
            raise LLMGraphBuilderException(f"Invalid Wikipedia language code: {language!r}")
        # Set language before searching
        wikipedia.set_lang(language)
        # Convert underscores to spaces for Wikipedia API search
        results = wikipedia.search(wiki_query.replace('_', ' '), results=1, suggestion=False)
        docs = []
        print(f"Results from Wikipedia search for query '{wiki_query}': {results}")
        if not results:
            raise LLMGraphBuilderException(f"No Wikipedia results found for query '{wiki_query}' in language '{language}'")
        try:
            page = wikipedia.page(results[0], auto_suggest=False, redirect=True, preload=False)
            docs.append(Document(page_content=page.content[:100000], metadata={"title": page.title,"source": page.url}))
        # break  # Only load the first result
        except wikipedia.exceptions.DisambiguationError as e:
            logger.warning("Disambiguation error for query '%s': %s", wiki_query, str(e))
        # pages = WikipediaLoader(
        #     query=wiki_query,
        #     lang=language,
        #     load_all_available_meta=False,
        #     doc_content_chars_max=100000,
        #     load_max_docs=1
        # ).load()
        file_name = wiki_query.strip()
        logger.info("Total Pages from Wikipedia = %d", len(docs))
        return file_name, docs
    except JSONDecodeError as exc:
        message = "Wikipedia returned an invalid response, possibly due to rate limiting."
        logger.exception("Failed to process Wikipedia query: %s", str(exc))
        raise LLMGraphBuilderException(message) from exc
    except Exception as exc:
        message = "Failed To Process Wikipedia Query"
        error_message = str(exc)
        logger.exception("Failed To Process Wikipedia Query, Exception Stack trace: %s", error_message)
        raise LLMGraphBuilderException(f"{error_message} {message}") from exc
