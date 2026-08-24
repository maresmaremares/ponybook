# The voices

58 voices ship with the Ponybook model: the My Little Pony cast, the
Team Fortress 2 cast (handy when no pony fits a gruff stallion, a
villain, or an adult man), and a dedicated **Anon** voice. Utterance
counts hint at training data volume — higher usually means a steadier
voice.

| id | voice | character sketch (used by the LLM when casting) | utterances |
|---:|-------|--------------------------------------------------|-----------:|
| 0 | Apple Bloom | energetic young farm filly, earnest kid | 1296 |
| 1 | Applejack | honest hardworking farm mare, southern drawl, dependable | 3143 |
| 2 | Autumn Blaze | bubbly whimsical chatterbox, loves talking | 161 |
| 3 | Big Mac | stoic deep-voiced man of few words | 222 |
| 4 | Cadance | warm caring princess, gentle and motherly | 165 |
| 5 | Celestia | regal wise mentor, serene authority | 583 |
| 6 | Cheerilee | friendly patient schoolteacher | 111 |
| 7 | Chrysalis | sneering theatrical villainess queen | 178 |
| 8 | Cozy Glow | sweet-voiced child with a scheming villain streak | 157 |
| 9 | Diamond Tiara | spoiled rich brat, condescending | 102 |
| 10 | Discord | chaotic sardonic trickster, dramatic wit | 476 |
| 11 | Fluttershy | very shy soft-spoken gentle soul | 1792 |
| 12 | Goldie Delicious | eccentric elderly storyteller | 177 |
| 13 | Granny Smith | cranky rambling old granny | 286 |
| 14 | Luna | solemn dramatic night princess, formal archaic speech | 191 |
| 15 | Maud | deadpan monotone, dry humor, unflappable | 177 |
| 16 | Mrs. Cake | bustling motherly baker | 135 |
| 17 | Pinkie | hyperactive loud party girl, random joy | 2080 |
| 18 | Rainbow | brash cocky tomboy athlete, competitive | 2333 |
| 19 | Rarity | dramatic refined fashionista, theatrical elegance | 2383 |
| 20 | Scootaloo | scrappy tomboy kid | 774 |
| 21 | Shining Armor | earnest soldier captain, protective big brother | 118 |
| 22 | Spike | snarky loyal kid assistant | 1791 |
| 23 | Spitfire | no-nonsense drill-sergeant flight captain | 134 |
| 24 | Starlight | awkward earnest reformed villain, problem-solver | 1125 |
| 25 | Sunburst | bookish awkward scholar, rambling | 198 |
| 26 | Sunset Shimmer | confident level-headed reformed bad girl | 549 |
| 27 | Sweetie Belle | squeaky sweet little kid | 771 |
| 28 | Thorax | timid gentle soft-spoken nervous type | 124 |
| 29 | Tirek | deep menacing villain warlord | 150 |
| 30 | Trixie | boastful stage magician, grandiose third-person | 609 |
| 31 | Twilight | earnest bookish perfectionist heroine | 4628 |
| 32 | Zecora | wise mystical shaman, exotic accent | 111 |
| 33 | Demo | boisterous drunken scottish demolitions man | 571 |
| 34 | Engineer | laid-back practical texan inventor | 665 |
| 35 | Heavy | slow deep russian giant, simple and direct | 807 |
| 36 | Medic | manic gleeful german doctor | 489 |
| 37 | Merasmus | bombastic theatrical evil wizard | 739 |
| 38 | Pauling | overworked deadpan competent assistant | 317 |
| 39 | Scout | fast-talking cocky boston brat | 992 |
| 40 | Sniper | dry laconic australian professional | 852 |
| 41 | Soldier | unhinged shouting patriotic drill-sergeant | 898 |
| 42 | Spy | suave sardonic french gentleman | 691 |
| 43 | Saxton Hale | over-the-top macho australian adventurer CEO | 268 |
| 44 | Administrator | cold commanding older woman, menacing authority | 751 |
| 45 | Pyro | muffled mumbling, unintelligible novelty | 49 |
| 46 | Smolder | sarcastic tough dragon girl | 276 |
| 47 | Quibble Pants | pedantic nerdy superfan, fast nitpicking | 194 |
| 48 | Silverstream | excitable naive wide-eyed girl | 197 |
| 49 | Sandbar | chill laid-back surfer-dude teen | 189 |
| 50 | Yona | loud proud boisterous yak girl | 183 |
| 51 | Gallus | sarcastic street-smart teen boy | 171 |
| 52 | Ember | blunt no-nonsense tomboy leader | 166 |
| 53 | Ocellus | shy studious quiet girl | 134 |
| 54 | AK Yearling | adventurous no-nonsense author-explorer | 104 |
| 55 | Gilda | tough abrasive bully with a soft spot | 101 |
| 56 | Derpy | ditzy sweet clumsy mare | 56 |
| 57 | Anon | laid-back mellow everyman, deadpan slacker drawl | 413 |

## Anon

Any character named *Anon*, *Anonymous*, or *Nonny* is always cast to the
Anon voice (id 57) before any other matching happens — made for
second-person fics.

## How casting works

1. Fixed casts (Anon) first.
2. Name matches: a character sharing a voice's name casts itself
   ("Princess Celestia" → Celestia; "Twilight Sparkle" → Twilight).
3. Everyone else: the LLM reads the character's sample lines and picks the
   unused voice whose persona fits best — every character gets a
   DIFFERENT voice (only exact name matches may share one). Leftovers
   draw from unused voices, best-trained first.
4. You can override any voice, strength multiplier, and dialogue color in
   the Casting dialog; manual choices are never overwritten.

## Emotion control

Each line carries an emotion (neutral, happy, sad, angry, annoyed,
fearful, surprised, calm, disgusted, whispering*, shouting), an energy
(0–1), and a strength (0–2.3, how theatrical). The LLM sets them from
context; the Delivery box biases the whole book ("flat and deadpan",
"energetic radio drama"); right-click any line to override it.

*whispering renders as calm — the model has no true whisper.
