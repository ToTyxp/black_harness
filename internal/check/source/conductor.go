package source

import "strings"

// SHA-256 of the original declarative assets at 34b70c13aa33e8052f001f2d97695b91aea87f88.
// Only the retired rollback row in rules/REPO_HYGIENE.md has been removed.
var conductorAssets = map[string]string{
	"boxes/conductor/agents/bbx-deputy-lead.md":       "fcdef02c281a4594edf047d45ff15cabb9dff5d50848a8d451e184f751814451",
	"boxes/conductor/agents/bbx-relay.md":             "19b4de12645b6ab063b59d4c26ffa634b59717070508f98e08f04fa13d12e791",
	"boxes/conductor/agents/bbx-scout.md":             "ed71d3fbbb5ca1313992580288e86bada7b7b499af0d4b9ee56bf19ec71d58cb",
	"boxes/conductor/agents/bbx-squad-lead.md":        "4ece6dcc83cfbe818d3c933dc7471aec0b148c991754a587e24ff47358b24ec5",
	"boxes/conductor/plugin.json":                     "1b09069ea31c5ece8deb97dca3c278fab26e79af1dfe957fe4a907958516c683",
	"boxes/conductor/prompts/CODEX.md":                "d859c1fbc3428c95817f376604d28e7e537fc7f168f7b54c06267b027d128180",
	"boxes/conductor/prompts/CODE_REVIEW_PROMPT.md":   "fbe3f5a233945b0de8dee147e68858e5a35cb7e1528265f91911b01de4be5a48",
	"boxes/conductor/prompts/CODE_REVIEW_SCHEMA.json": "878a799319f3b5c2477ee8b3ba02f615f3e5d2afc9b74a2d985e43f22acdcf08",
	"boxes/conductor/prompts/PLAN_AUDIT_PROMPT.md":    "67ef02266c90e959a36cc69fa308a37a972cb76979a031f9bb8293decb5ef482",
	"boxes/conductor/rules/GEMINI.md":                 "f69092351c0df707a7f4460b52ab3a4a73341671fa549b5cd87d8c8251087728",
	"boxes/conductor/rules/REPO_HYGIENE.md":           "98989a0cd1432b92bce43e2fb4d31195f985526a1a08d75491cdf081ca1b4234",
	"boxes/conductor/rules/WORKFLOWS.md":              "fcdb05668e98dad4d35b88952ec14bdd75561172792556265ca4f499ed1d9dd4",
	"boxes/conductor/skills/bbx-plan-max/SKILL.md":    "f2782d3ba56fcc7b6bbde8d0abaa2efc325d048978da4d5ad9d554dbb5bf43f5",
}

func isConductorPath(name string) bool {
	return strings.HasPrefix(name, "boxes/conductor/")
}
