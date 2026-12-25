"""Typed schemas (ontologies): stored in the user's database, used by the graphrag extraction engine.

  model.py     SavedSchema, validation, KEY -> EXISTENCE for extraction
  store.py     save (new version) / list / get / delete  (:__Schema__ nodes)
  convert.py   JSON, YAML and OWL/RDF import; JSON/YAML export
  generate.py  from text, files or the database
"""
