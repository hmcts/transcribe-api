"""Document generation: uploaded Word templates filled with a judge's answers.

from transcribe_api.documents import WordDocument
doc = WordDocument.from_template("template.docx")
doc.populate_content_controls({"Field": "value"})
doc.save("output.docx")
"""

from transcribe_api.documents.word_document import WordDocument

__all__ = ["WordDocument"]
