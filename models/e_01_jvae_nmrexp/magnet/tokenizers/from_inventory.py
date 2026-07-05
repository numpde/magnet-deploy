"""
Fixed Hugging Face WordLevel tokenizer from explicit non-special tokens.

`FromInventoryTokenizer` receives discovered token strings, places them after
the `SpecialTokens` reserved prefix, and builds a deterministic HF tokenizer
whose WordLevel ids match that vocabulary order.
"""

from __future__ import annotations

from typing import Self

from tokenizers import Tokenizer
from tokenizers.models import WordLevel
from tokenizers.pre_tokenizers import WhitespaceSplit
from tokenizers.processors import TemplateProcessing
from transformers import PreTrainedTokenizerFast

from magnet.tokenizers.special_tokens import SpecialTokens


class FromInventoryTokenizer(PreTrainedTokenizerFast):
    """
    Concrete HF tokenizer for an ordered inventory vocabulary.

    The class deliberately adds no custom encode/decode behavior. It packages a
    fixed WordLevel vocabulary, whitespace pre-tokenization for already
    serialized token streams, and BOS/EOS post-processing under a stable type.
    """

    @classmethod
    def from_tokens(
            cls,
            tokens: tuple[str, ...],
            *,
            special_tokens: SpecialTokens,
    ) -> Self:
        """
        Build the tokenizer from the non-special token vocabulary.
        """

        vocabulary = special_tokens.vocabulary(tokens)
        bos_token = special_tokens.bos_token
        eos_token = special_tokens.eos_token

        # HF WordLevel ids are exactly the supplied vocab ids; no trainer is run.
        token_to_id = {
            token: i
            for i, token in enumerate(vocabulary)
        }

        tokenizer = Tokenizer(WordLevel(vocab=token_to_id, unk_token=special_tokens.unk_token))

        # This is for serialized/pre-split token streams. Raw domain strings
        # must pass through their domain tokenizer first, then call this HF
        # tokenizer with split tokens.
        tokenizer.pre_tokenizer = WhitespaceSplit()

        tokenizer.post_processor = TemplateProcessing(
            single=f"{bos_token} $A {eos_token}",
            special_tokens=[
                (bos_token, token_to_id[bos_token]),
                (eos_token, token_to_id[eos_token]),
            ],
        )

        return cls(
            tokenizer_object=tokenizer,
            clean_up_tokenization_spaces=False,
            **special_tokens.tokenizer_kwargs(),
        )
