import math

from google.genai.types import (
    HarmBlockThreshold,
    HarmCategory,
    SafetySetting,
)

from utils import optional_task

USAGE_FIELDS = (
    "prompt_token_count",
    "cached_content_token_count",
    "candidates_token_count",
    "thoughts_token_count",
    "tool_use_prompt_token_count",
    "total_token_count",
)


def usage_metadata_to_dict(usage_metadata) -> dict:
    """Flatten the SDK's ``usage_metadata`` into ``{field: int}`` (missing counts become 0)."""
    return {field: getattr(usage_metadata, field, None) or 0 for field in USAGE_FIELDS}


def normalize_embedding(embedding: list[float]):
    """L2-normalize an embedding to exact unit length.

    OpenAI's text-embedding-3 vectors are only approximately normalized (norm
    ~1.0 +/- 0.0001), which occasionally violates the `snippet_embeddings`
    `embedding_normalized` check and skews inner-product (`<#>`) similarity.
    Returns the input unchanged if its norm is zero.
    """
    norm = math.sqrt(sum(value * value for value in embedding))
    if norm == 0.0:
        return embedding
    return [value / norm for value in embedding]


def get_safety_settings():
    return [
        SafetySetting(
            category=HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
            threshold=HarmBlockThreshold.BLOCK_NONE,
        ),
        SafetySetting(
            category=HarmCategory.HARM_CATEGORY_HATE_SPEECH,
            threshold=HarmBlockThreshold.BLOCK_NONE,
        ),
        SafetySetting(
            category=HarmCategory.HARM_CATEGORY_HARASSMENT,
            threshold=HarmBlockThreshold.BLOCK_NONE,
        ),
        SafetySetting(
            category=HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
            threshold=HarmBlockThreshold.BLOCK_NONE,
        ),
        SafetySetting(
            category=HarmCategory.HARM_CATEGORY_CIVIC_INTEGRITY,
            threshold=HarmBlockThreshold.BLOCK_NONE,
        ),
    ]


@optional_task(log_prints=True, retries=3)
def create_new_label_and_assign_to_snippet(supabase_client, snippet_id, label):
    english_label_text = label["english"]
    spanish_label_text = label["spanish"]

    # Create the label
    label = supabase_client.create_new_label(english_label_text, spanish_label_text)

    # Assign the label to the snippet
    supabase_client.assign_label_to_snippet(label_id=label["id"], snippet_id=snippet_id)


@optional_task(log_prints=True, retries=3)
def delete_vector_embedding_of_snippet(supabase_client, snippet_id):
    supabase_client.delete_vector_embedding_of_snippet(snippet_id)


def stale_ai_snippet_labels(snippet_labels: list[dict], disinformation_categories: list[dict]) -> list[dict]:
    """Pipeline-applied labels that no longer match any of the new disinformation categories.

    A snippet_label is pipeline-applied when its label is AI-suggested and nobody applied it (applied_by is
    null). Labels applied or upvoted by users are never returned.
    """
    keep = set()
    for category in disinformation_categories or []:
        for text in (category.get("english"), category.get("spanish")):
            if text:
                keep.add(text.strip().lower())

    stale = []
    for snippet_label in snippet_labels:
        label = snippet_label.get("label") or {}
        if not label.get("is_ai_suggested") or snippet_label.get("applied_by"):
            continue
        if (snippet_label.get("upvote_count") or 0) > 0:
            continue
        texts = {str(label.get(key) or "").strip().lower() for key in ("text", "text_spanish")}
        if texts & keep:
            continue
        stale.append(snippet_label)
    return stale


@optional_task(log_prints=True, retries=3)
def remove_stale_ai_labels(supabase_client, snippet_id, disinformation_categories):
    """Drop pipeline-applied labels that the latest analysis no longer supports (user labels untouched)."""
    existing = supabase_client.get_snippet_labels(snippet_id)
    for snippet_label in stale_ai_snippet_labels(existing, disinformation_categories):
        label_text = (snippet_label.get("label") or {}).get("text")
        print(f"Removing stale AI label '{label_text}' from snippet {snippet_id}")
        supabase_client.delete_snippet_label(snippet_label["id"])


@optional_task(log_prints=True, retries=3)
def postprocess_snippet(supabase_client, snippet_id, disinformation_categories):
    # A re-analysed snippet (Stage 3 requeue or Stage 4 review) must not keep AI labels the new analysis dropped
    remove_stale_ai_labels(supabase_client, snippet_id, disinformation_categories)

    # Create new labels based on the response and assign them to the snippet
    for category in disinformation_categories:
        create_new_label_and_assign_to_snippet(supabase_client, snippet_id, category)

    # Delete the vector embedding of the old snippet (if any) to trigger a new embedding
    delete_vector_embedding_of_snippet(supabase_client, snippet_id)
