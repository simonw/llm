import hashlib
import json
import time
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import islice
from typing import Any, cast

from sqlite_utils import Database
from sqlite_utils.db import Table

from .embeddings_migrations import embeddings_migrations
from .models import Attachment, EmbeddingModel


@dataclass
class Entry:
    id: str
    score: float | None
    content: str | None = None
    metadata: dict[str, Any] | None = None
    content_type: str | None = None


class Collection:
    class DoesNotExist(Exception):
        pass

    def __init__(
        self,
        name: str,
        db: Database | None = None,
        *,
        model: EmbeddingModel | None = None,
        model_id: str | None = None,
        create: bool = True,
    ) -> None:
        """
        A collection of embeddings

        Returns the collection with the given name, creating it if it does not exist.

        If you set create=False a Collection.DoesNotExist exception will be raised if the
        collection does not already exist.

        Args:
            db (sqlite_utils.Database): Database to store the collection in
            name (str): Name of the collection
            model (llm.models.EmbeddingModel, optional): Embedding model to use
            model_id (str, optional): Alternatively, ID of the embedding model to use
            create (bool, optional): Whether to create the collection if it does not exist
        """
        import llm

        self.db = db or Database(memory=True)
        self.name = name
        self._model = model

        embeddings_migrations.apply(self.db)

        rows = list(self.db["collections"].rows_where("name = ?", [self.name]))
        if rows:
            row = rows[0]
            self.id = row["id"]
            self.model_id = row["model"]
            if self._model is not None and self._model.model_id != self.model_id:
                self._model = None
        else:
            if create:
                # Collection does not exist, so model or model_id is required
                if not model and not model_id:
                    raise ValueError(
                        "Either model= or model_id= must be provided when creating a new collection"
                    )
                # Create it
                if model_id:
                    # Resolve alias
                    model = llm.get_embedding_model(model_id)
                    self._model = model
                model_id = cast(EmbeddingModel, model).model_id
                self.id = (
                    cast(Table, self.db["collections"])
                    .insert(
                        {
                            "name": self.name,
                            "model": model_id,
                        }
                    )
                    .last_pk
                )
            else:
                raise self.DoesNotExist(f"Collection '{name}' does not exist")

    def model(self) -> EmbeddingModel:
        "Return the embedding model used by this collection"
        import llm

        if self._model is None:
            self._model = llm.get_embedding_model(self.model_id)

        return cast(EmbeddingModel, self._model)

    def count(self) -> int:
        """
        Count the number of items in the collection.

        Returns:
            int: Number of items in the collection
        """
        return next(
            self.db.query(
                """
            select count(*) as c from embeddings where collection_id = (
                select id from collections where name = ?
            )
            """,
                (self.name,),
            )
        )["c"]

    @staticmethod
    def _materialize(
        value: str | bytes | Attachment,
    ) -> str | bytes | Attachment:
        """Resolve an attachment once while retaining its path and URL context."""
        if not isinstance(value, Attachment):
            return value
        if value.type is not None and value.content is not None:
            return value
        content_type = value.resolve_type()
        if content_type is None:
            raise ValueError("Attachment has no content type")
        content = value.content_bytes()
        if content is None:
            raise ValueError("Attachment has no content")
        return Attachment(
            type=content_type,
            path=value.path,
            url=value.url,
            content=content,
            _id=value._id,
        )

    @staticmethod
    def _format_failed_ids(ids: list[str], limit: int = 10) -> str:
        if len(ids) == 1:
            return f"While embedding item {ids[0]!r}"
        preview = ", ".join(repr(item_id) for item_id in ids[:limit])
        if len(ids) > limit:
            preview += f" (and {len(ids) - limit} more)"
        return f"While embedding batch of {len(ids)} items: {preview}"

    def embed(
        self,
        id: str,
        value: str | bytes | Attachment,
        metadata: dict[str, Any] | None = None,
        store: bool = False,
        *,
        key: str | None = None,
    ) -> None:
        """
        Embed value and store it in the collection with a given ID.

        Args:
            id (str): ID for the value
            value (str, bytes or Attachment): value to be embedded
            metadata (dict, optional): Metadata to be stored
            store (bool, optional): Whether to store the value in the content or content_blob column
            key (str, optional): API key or stored key alias to use
        """
        from llm import encode

        try:
            value = self._materialize(value)
            content_hash = self.content_hash(value)
            if self.db["embeddings"].count_where(
                "content_hash = ? and collection_id = ? and id = ?",
                [content_hash, self.id, id],
            ):
                return
            embedding = self.model().embed(value, key=key)
        except Exception as ex:
            ex.add_note(self._format_failed_ids([id]))
            raise
        cast(Table, self.db["embeddings"]).insert(
            {
                "collection_id": self.id,
                "id": id,
                "embedding": encode(embedding),
                "content": value if (store and isinstance(value, str)) else None,
                "content_blob": (
                    value.content_bytes()
                    if (store and isinstance(value, Attachment))
                    else value if (store and isinstance(value, bytes)) else None
                ),
                "content_type": (
                    value.resolve_type() if isinstance(value, Attachment) else None
                ),
                "content_hash": content_hash,
                "metadata": json.dumps(metadata) if metadata else None,
                "updated": int(time.time()),
            },
            replace=True,
        )

    def embed_multi(
        self,
        entries: Iterable[tuple[str, str | bytes | Attachment]],
        store: bool = False,
        batch_size: int = 100,
        *,
        key: str | None = None,
    ) -> None:
        """
        Embed multiple texts and store them in the collection with given IDs.

        Args:
            entries (iterable): Iterable of (id: str, text: str) tuples
            store (bool, optional): Whether to store the text in the content column
            batch_size (int, optional): custom maximum batch size to use
            key (str, optional): API key or stored key alias to use
        """
        self.embed_multi_with_metadata(
            ((id, value, None) for id, value in entries),
            store=store,
            batch_size=batch_size,
            key=key,
        )

    def embed_multi_with_metadata(
        self,
        entries: Iterable[tuple[str, str | bytes | Attachment, dict[str, Any] | None]],
        store: bool = False,
        batch_size: int = 100,
        *,
        key: str | None = None,
    ) -> None:
        """
        Embed multiple values along with metadata and store them in the collection with given IDs.

        Args:
            entries (iterable): Iterable of (id: str, value: str or bytes, metadata: None or dict)
            store (bool, optional): Whether to store the value in the content or content_blob column
            batch_size (int, optional): custom maximum batch size to use
            key (str, optional): API key or stored key alias to use
        """
        import llm

        batch_size = min(batch_size, (self.model().batch_size or batch_size))
        iterator = iter(entries)
        collection_id = self.id
        while True:
            batch: list[tuple[str, str | bytes | Attachment, dict[str, Any] | None]] = (
                []
            )
            for id, value, metadata in islice(iterator, batch_size):
                try:
                    materialized = self._materialize(value)
                except Exception as ex:
                    ex.add_note(self._format_failed_ids([id]))
                    raise
                batch.append((id, materialized, metadata))
            if not batch:
                break
            # Calculate hashes first
            items_and_hashes = []
            for item in batch:
                try:
                    content_hash = self.content_hash(item[1])
                except Exception as ex:
                    ex.add_note(self._format_failed_ids([item[0]]))
                    raise
                items_and_hashes.append((item, content_hash))
            # Skip only IDs whose own content is unchanged.
            existing_items = {
                (row["id"], row["content_hash"])
                for row in self.db.query(
                    """
                    select id, content_hash from embeddings
                    where collection_id = ? and content_hash in ({})
                    """.format(",".join("?" for _ in items_and_hashes)),
                    [collection_id]
                    + [item_and_hash[1] for item_and_hash in items_and_hashes],
                )
            }
            filtered_batch = [
                item
                for item, content_hash in items_and_hashes
                if (item[0], content_hash) not in existing_items
            ]
            consumed = 0

            def iter_batch_values(
                items: list[
                    tuple[str, str | bytes | Attachment, dict[str, Any] | None]
                ],
            ):
                nonlocal consumed
                for item in items:
                    consumed += 1
                    yield item[1]

            embeddings: list[list[float]] = []
            try:
                embeddings.extend(
                    self.model().embed_multi(iter_batch_values(filtered_batch), key=key)
                )
            except Exception as ex:
                in_flight = filtered_batch[len(embeddings) : consumed]
                failed_ids = [
                    item[0]
                    for item in (
                        in_flight or filtered_batch[len(embeddings) :] or filtered_batch
                    )
                ]
                if failed_ids:
                    ex.add_note(self._format_failed_ids(failed_ids))
                raise
            if len(embeddings) != len(filtered_batch):
                raise ValueError(
                    f"Expected {len(filtered_batch)} embeddings, "
                    f"got {len(embeddings)}"
                )
            with self.db.atomic():
                cast(Table, self.db["embeddings"]).insert_all(
                    (
                        {
                            "collection_id": collection_id,
                            "id": id,
                            "embedding": llm.encode(embedding),
                            "content": (
                                value if (store and isinstance(value, str)) else None
                            ),
                            "content_blob": (
                                value.content_bytes()
                                if (store and isinstance(value, Attachment))
                                else (
                                    value
                                    if (store and isinstance(value, bytes))
                                    else None
                                )
                            ),
                            "content_type": (
                                value.resolve_type()
                                if isinstance(value, Attachment)
                                else None
                            ),
                            "content_hash": self.content_hash(value),
                            "metadata": json.dumps(metadata) if metadata else None,
                            "updated": int(time.time()),
                        }
                        for (embedding, (id, value, metadata)) in zip(
                            embeddings, filtered_batch
                        )
                    ),
                    replace=True,
                )

    def similar_by_vector(
        self,
        vector: list[float],
        number: int = 10,
        skip_id: str | None = None,
        prefix: str | None = None,
    ) -> list[Entry]:
        """
        Find similar items in the collection by a given vector.

        Args:
            vector (list): Vector to search by
            number (int, optional): Number of similar items to return
            skip_id (str, optional): An ID to exclude from the results
            prefix: (str, optional): Filter results to IDs witih this prefix

        Returns:
            list: List of Entry objects
        """
        import llm

        def distance_score(other_encoded):
            other_vector = llm.decode(other_encoded)
            return llm.cosine_similarity(other_vector, vector)

        self.db.register_function(distance_score, replace=True)

        where_bits = ["collection_id = ?"]
        where_args = [str(self.id)]

        if prefix:
            where_bits.append("id LIKE ? || '%'")
            where_args.append(prefix)

        if skip_id:
            where_bits.append("id != ?")
            where_args.append(skip_id)

        return [
            Entry(
                id=row["id"],
                score=row["score"],
                content=row["content"],
                metadata=json.loads(row["metadata"]) if row["metadata"] else None,
                content_type=row["content_type"],
            )
            for row in self.db.query(
                """
            select id, content, content_type, metadata,
                distance_score(embedding) as score
            from embeddings
            where {where}
            order by score desc limit {number}
        """.format(
                    where=" and ".join(where_bits),
                    number=number,
                ),
                where_args,
            )
        ]

    def similar_by_id(
        self, id: str, number: int = 10, prefix: str | None = None
    ) -> list[Entry]:
        """
        Find similar items in the collection by a given ID.

        Args:
            id (str): ID to search by
            number (int, optional): Number of similar items to return
            prefix: (str, optional): Filter results to IDs with this prefix

        Returns:
            list: List of Entry objects
        """
        import llm

        matches = list(
            self.db["embeddings"].rows_where(
                "collection_id = ? and id = ?", (self.id, id)
            )
        )
        if not matches:
            raise self.DoesNotExist("ID not found")
        embedding = matches[0]["embedding"]
        comparison_vector = llm.decode(embedding)
        return self.similar_by_vector(
            comparison_vector, number, skip_id=id, prefix=prefix
        )

    def similar(
        self,
        value: str | bytes | Attachment,
        number: int = 10,
        prefix: str | None = None,
    ) -> list[Entry]:
        """
        Find similar items in the collection by a given value.

        Args:
            value (str, bytes or Attachment): value to search by
            number (int, optional): Number of similar items to return
            prefix: (str, optional): Filter results to IDs with this prefix

        Returns:
            list: List of Entry objects
        """
        comparison_vector = self.model().embed(self._materialize(value))
        return self.similar_by_vector(comparison_vector, number, prefix=prefix)

    @classmethod
    def exists(cls, db: Database, name: str) -> bool:
        """
        Does this collection exist in the database?

        Args:
            name (str): Name of the collection
        """
        rows = list(db["collections"].rows_where("name = ?", [name]))
        return bool(rows)

    def delete(self):
        """
        Delete the collection and its embeddings from the database
        """
        with self.db.atomic():
            self.db.execute("delete from embeddings where collection_id = ?", [self.id])
            self.db.execute("delete from collections where id = ?", [self.id])

    @staticmethod
    def content_hash(input: str | bytes | Attachment) -> bytes:
        "Hash content for deduplication. Override to change hashing behavior."
        if isinstance(input, Attachment):
            content_type = input.resolve_type()
            if content_type is None:
                raise ValueError("Attachment has no content type")
            content = input.content_bytes()
            if content is None:
                raise ValueError("Attachment has no content")
            content_to_hash = (
                b"llm-attachment\0" + content_type.encode("utf8") + b"\0" + content
            )
        elif isinstance(input, str):
            content_to_hash = input.encode("utf8")
        else:
            content_to_hash = input
        return hashlib.md5(content_to_hash).digest()
