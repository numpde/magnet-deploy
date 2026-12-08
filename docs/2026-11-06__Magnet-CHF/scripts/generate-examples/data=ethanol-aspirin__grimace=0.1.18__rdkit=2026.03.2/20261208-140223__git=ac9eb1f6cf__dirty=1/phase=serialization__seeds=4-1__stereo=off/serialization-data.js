// Recorded by scripts/generate-examples.py; see the adjacent manifest.json.
const serializationExamples = {
  "examples": [
    {
      "input": "CCO",
      "name": "Ethanol",
      "paths": [
        {
          "seed": 4,
          "smiles": "CCO",
          "steps": [
            {
              "after": "C",
              "choices": [
                "C",
                "O"
              ],
              "prefix": "",
              "selected": "C"
            },
            {
              "after": "CC",
              "choices": [
                "(",
                "C"
              ],
              "prefix": "C",
              "selected": "C"
            },
            {
              "after": "CCO",
              "choices": [
                "O"
              ],
              "prefix": "CC",
              "selected": "O"
            }
          ]
        },
        {
          "seed": 1,
          "smiles": "C(O)C",
          "steps": [
            {
              "after": "C",
              "choices": [
                "C",
                "O"
              ],
              "prefix": "",
              "selected": "C"
            },
            {
              "after": "C(",
              "choices": [
                "(",
                "C"
              ],
              "prefix": "C",
              "selected": "("
            },
            {
              "after": "C(O",
              "choices": [
                "C",
                "O"
              ],
              "prefix": "C(",
              "selected": "O"
            },
            {
              "after": "C(O)",
              "choices": [
                ")"
              ],
              "prefix": "C(O",
              "selected": ")"
            },
            {
              "after": "C(O)C",
              "choices": [
                "C"
              ],
              "prefix": "C(O)",
              "selected": "C"
            }
          ]
        }
      ]
    },
    {
      "input": "CC(=O)Oc1ccccc1C(=O)O",
      "name": "Aspirin",
      "paths": [
        {
          "seed": 4,
          "smiles": "CC(Oc1c(C(O)=O)cccc1)=O",
          "steps": [
            {
              "after": "C",
              "choices": [
                "C",
                "O",
                "c"
              ],
              "prefix": "",
              "selected": "C"
            },
            {
              "after": "CC",
              "choices": [
                "(",
                "C"
              ],
              "prefix": "C",
              "selected": "C"
            },
            {
              "after": "CC(",
              "choices": [
                "("
              ],
              "prefix": "CC",
              "selected": "("
            },
            {
              "after": "CC(O",
              "choices": [
                "=",
                "O"
              ],
              "prefix": "CC(",
              "selected": "O"
            },
            {
              "after": "CC(Oc",
              "choices": [
                "c"
              ],
              "prefix": "CC(O",
              "selected": "c"
            },
            {
              "after": "CC(Oc1",
              "choices": [
                "1"
              ],
              "prefix": "CC(Oc",
              "selected": "1"
            },
            {
              "after": "CC(Oc1c",
              "choices": [
                "c"
              ],
              "prefix": "CC(Oc1",
              "selected": "c"
            },
            {
              "after": "CC(Oc1c(",
              "choices": [
                "(",
                "c"
              ],
              "prefix": "CC(Oc1c",
              "selected": "("
            },
            {
              "after": "CC(Oc1c(C",
              "choices": [
                "C",
                "c"
              ],
              "prefix": "CC(Oc1c(",
              "selected": "C"
            },
            {
              "after": "CC(Oc1c(C(",
              "choices": [
                "("
              ],
              "prefix": "CC(Oc1c(C",
              "selected": "("
            },
            {
              "after": "CC(Oc1c(C(O",
              "choices": [
                "=",
                "O"
              ],
              "prefix": "CC(Oc1c(C(",
              "selected": "O"
            },
            {
              "after": "CC(Oc1c(C(O)",
              "choices": [
                ")"
              ],
              "prefix": "CC(Oc1c(C(O",
              "selected": ")"
            },
            {
              "after": "CC(Oc1c(C(O)=",
              "choices": [
                "="
              ],
              "prefix": "CC(Oc1c(C(O)",
              "selected": "="
            },
            {
              "after": "CC(Oc1c(C(O)=O",
              "choices": [
                "O"
              ],
              "prefix": "CC(Oc1c(C(O)=",
              "selected": "O"
            },
            {
              "after": "CC(Oc1c(C(O)=O)",
              "choices": [
                ")"
              ],
              "prefix": "CC(Oc1c(C(O)=O",
              "selected": ")"
            },
            {
              "after": "CC(Oc1c(C(O)=O)c",
              "choices": [
                "c"
              ],
              "prefix": "CC(Oc1c(C(O)=O)",
              "selected": "c"
            },
            {
              "after": "CC(Oc1c(C(O)=O)cc",
              "choices": [
                "c"
              ],
              "prefix": "CC(Oc1c(C(O)=O)c",
              "selected": "c"
            },
            {
              "after": "CC(Oc1c(C(O)=O)ccc",
              "choices": [
                "c"
              ],
              "prefix": "CC(Oc1c(C(O)=O)cc",
              "selected": "c"
            },
            {
              "after": "CC(Oc1c(C(O)=O)cccc",
              "choices": [
                "c"
              ],
              "prefix": "CC(Oc1c(C(O)=O)ccc",
              "selected": "c"
            },
            {
              "after": "CC(Oc1c(C(O)=O)cccc1",
              "choices": [
                "1"
              ],
              "prefix": "CC(Oc1c(C(O)=O)cccc",
              "selected": "1"
            },
            {
              "after": "CC(Oc1c(C(O)=O)cccc1)",
              "choices": [
                ")"
              ],
              "prefix": "CC(Oc1c(C(O)=O)cccc1",
              "selected": ")"
            },
            {
              "after": "CC(Oc1c(C(O)=O)cccc1)=",
              "choices": [
                "="
              ],
              "prefix": "CC(Oc1c(C(O)=O)cccc1)",
              "selected": "="
            },
            {
              "after": "CC(Oc1c(C(O)=O)cccc1)=O",
              "choices": [
                "O"
              ],
              "prefix": "CC(Oc1c(C(O)=O)cccc1)=",
              "selected": "O"
            }
          ]
        },
        {
          "seed": 1,
          "smiles": "C(O)(c1c(OC(C)=O)cccc1)=O",
          "steps": [
            {
              "after": "C",
              "choices": [
                "C",
                "O",
                "c"
              ],
              "prefix": "",
              "selected": "C"
            },
            {
              "after": "C(",
              "choices": [
                "(",
                "C"
              ],
              "prefix": "C",
              "selected": "("
            },
            {
              "after": "C(O",
              "choices": [
                "=",
                "C",
                "O",
                "c"
              ],
              "prefix": "C(",
              "selected": "O"
            },
            {
              "after": "C(O)",
              "choices": [
                ")",
                "c"
              ],
              "prefix": "C(O",
              "selected": ")"
            },
            {
              "after": "C(O)(",
              "choices": [
                "("
              ],
              "prefix": "C(O)",
              "selected": "("
            },
            {
              "after": "C(O)(c",
              "choices": [
                "=",
                "c"
              ],
              "prefix": "C(O)(",
              "selected": "c"
            },
            {
              "after": "C(O)(c1",
              "choices": [
                "1"
              ],
              "prefix": "C(O)(c",
              "selected": "1"
            },
            {
              "after": "C(O)(c1c",
              "choices": [
                "c"
              ],
              "prefix": "C(O)(c1",
              "selected": "c"
            },
            {
              "after": "C(O)(c1c(",
              "choices": [
                "(",
                "c"
              ],
              "prefix": "C(O)(c1c",
              "selected": "("
            },
            {
              "after": "C(O)(c1c(O",
              "choices": [
                "O",
                "c"
              ],
              "prefix": "C(O)(c1c(",
              "selected": "O"
            },
            {
              "after": "C(O)(c1c(OC",
              "choices": [
                "C"
              ],
              "prefix": "C(O)(c1c(O",
              "selected": "C"
            },
            {
              "after": "C(O)(c1c(OC(",
              "choices": [
                "("
              ],
              "prefix": "C(O)(c1c(OC",
              "selected": "("
            },
            {
              "after": "C(O)(c1c(OC(C",
              "choices": [
                "=",
                "C"
              ],
              "prefix": "C(O)(c1c(OC(",
              "selected": "C"
            },
            {
              "after": "C(O)(c1c(OC(C)",
              "choices": [
                ")"
              ],
              "prefix": "C(O)(c1c(OC(C",
              "selected": ")"
            },
            {
              "after": "C(O)(c1c(OC(C)=",
              "choices": [
                "="
              ],
              "prefix": "C(O)(c1c(OC(C)",
              "selected": "="
            },
            {
              "after": "C(O)(c1c(OC(C)=O",
              "choices": [
                "O"
              ],
              "prefix": "C(O)(c1c(OC(C)=",
              "selected": "O"
            },
            {
              "after": "C(O)(c1c(OC(C)=O)",
              "choices": [
                ")"
              ],
              "prefix": "C(O)(c1c(OC(C)=O",
              "selected": ")"
            },
            {
              "after": "C(O)(c1c(OC(C)=O)c",
              "choices": [
                "c"
              ],
              "prefix": "C(O)(c1c(OC(C)=O)",
              "selected": "c"
            },
            {
              "after": "C(O)(c1c(OC(C)=O)cc",
              "choices": [
                "c"
              ],
              "prefix": "C(O)(c1c(OC(C)=O)c",
              "selected": "c"
            },
            {
              "after": "C(O)(c1c(OC(C)=O)ccc",
              "choices": [
                "c"
              ],
              "prefix": "C(O)(c1c(OC(C)=O)cc",
              "selected": "c"
            },
            {
              "after": "C(O)(c1c(OC(C)=O)cccc",
              "choices": [
                "c"
              ],
              "prefix": "C(O)(c1c(OC(C)=O)ccc",
              "selected": "c"
            },
            {
              "after": "C(O)(c1c(OC(C)=O)cccc1",
              "choices": [
                "1"
              ],
              "prefix": "C(O)(c1c(OC(C)=O)cccc",
              "selected": "1"
            },
            {
              "after": "C(O)(c1c(OC(C)=O)cccc1)",
              "choices": [
                ")"
              ],
              "prefix": "C(O)(c1c(OC(C)=O)cccc1",
              "selected": ")"
            },
            {
              "after": "C(O)(c1c(OC(C)=O)cccc1)=",
              "choices": [
                "="
              ],
              "prefix": "C(O)(c1c(OC(C)=O)cccc1)",
              "selected": "="
            },
            {
              "after": "C(O)(c1c(OC(C)=O)cccc1)=O",
              "choices": [
                "O"
              ],
              "prefix": "C(O)(c1c(OC(C)=O)cccc1)=",
              "selected": "O"
            }
          ]
        }
      ]
    }
  ],
  "grimace_version": "0.1.18",
  "rdkit_version": "2026.03.2",
  "settings": {
    "canonical": false,
    "doRandom": true,
    "isomericSmiles": false,
    "kekuleSmiles": false,
    "rootedAtAtom": -1
  }
};
