"""Exact ZombieCash image prompt composition extracted from the private production bot.

Scene lists, visual directions, wardrobe options, camera compositions and branding
constraints are retained verbatim. This module does not call an image provider.
"""
from __future__ import annotations

import random
from .scene_history import choose_fresh_scene

SUPPORTED_STYLES = frozenset({"HORROR", "CARTOON", "PHOTO_PINUP"})


def build_image_prompt(style_mode: str) -> tuple[str, str]:
    """Return (complete prompt, selected scene) for one editorial style."""
    if style_mode not in SUPPORTED_STYLES:
        raise ValueError(f"Unsupported ZombieCash image style: {style_mode!r}")

    if style_mode == "HORROR":
        # NIGHTMARE & HORROR: varied, uncompromising live-action outbreak and body horror.
        scenes = [
            "inside a makeshift hospital morgue, a zipped body bag slowly bulges as a grey hand with blackened nails tears through the fabric; rows of cold steel drawers recede into darkness",
            "a deserted subway maintenance room after an outbreak, a wall of infected bodies fused together by dark tendrils, one cloudy eye opening in the wet concrete-like mass",
            "an abandoned field clinic where a zombie medic in a blood-stained surgical gown stands beneath a swinging lamp, holding a cracked specimen jar as something moves inside it",
            "a survivor opens a rusted freezer and finds a frost-covered undead face pressed against the inside of the glass, one milky eye staring directly outward",
            "a flooded underground car park, pale drowned infected rising between half-submerged vehicles, oily water rippling around torn clothing and ruined emergency lights",
            "a narrow apartment stairwell covered in frantic evacuation markings, a motionless infected body hangs upside down from the landing above, its jaw slack and fingers twitching",
            "a ruined supermarket freezer aisle, an emaciated undead creature crouched among spilled frozen food, frost on its decayed skin and a trail of dark footprints leading toward the lens",
            "a derelict church converted into a survivor shelter, pews overturned and candles guttering while a towering infected silhouette slowly unfolds behind the altar",
            "a close forensic-style view of an infected face behind cracked quarantine glass, swollen cloudy eyes, torn cheek prosthetics and a bloody handprint slowly sliding down the pane",
            "a deserted children's hospital corridor at night, abandoned wheelchairs facing a doorway where a grotesquely mutated adult infected figure is half-hidden in the shadows; no children present",
            "a collapsed highway tunnel filled with abandoned cars, a cluster of infected figures clinging unnaturally to the ceiling above a single burning road flare",
            "an industrial slaughterhouse repurposed as an outbreak quarantine zone, hanging plastic curtains stained dark, a huge infected silhouette pressing against them from the other side",
            "a survivor in a gas mask discovers an entire emergency response team turned into motionless infected, still seated around a radio table as the radio crackles",
            "a rain-lashed rooftop helipad, a badly decayed infected emergency pilot drags itself from a crashed rescue helicopter, rotor blades motionless and city fires below",
            "a dark elevator frozen between floors, its doors opening onto a cramped car filled with silent infected staring straight ahead, one slowly turning its head toward camera",
            "an abandoned botanical greenhouse overtaken by black vines, an infected gardener with fungal growths across the face emerges between wet leaves and shattered glass",
            "a ruined underground laboratory, a containment tank split open and a massive malformed infected specimen slumped across the floor beneath pulsing red warning lights",
            "a roadside evacuation bus at dawn, every window fogged from inside and dozens of bloody fingerprints appearing on the glass as a shadow moves between the seats",
            "a deserted motel room with a television flickering static, a blood-smeared bathroom mirror reflecting an infected figure that is not visible in the room itself",
            "a cold storage warehouse, a trail of discarded boots leads to a ceiling-high pile of abandoned protective suits with something breathing underneath",
            "a survivor shines a flashlight into a storm drain and illuminates a nest of pale infected faces packed tightly in the darkness, all looking upward at once",
            "a ruined train platform where an infected conductor stands perfectly still beside an open carriage, dark fluid dripping from one sleeve onto the yellow safety line",
            "a post-outbreak apartment kitchen, an infected mother-like adult figure stands motionless at the sink while dozens of flies circle a spoiled meal and a second silhouette appears in the doorway",
            "a military checkpoint at the edge of a dead city, abandoned hazmat suits lie in a row while one suit slowly rises as if still occupied",
            "a close-up of a survivor's gloved hand discovering a fresh bite mark through a torn sleeve, their flashlight revealing an infected face reflected in a dark window behind them",
            "a ruined underground swimming pool, pale infected bodies suspended beneath still black water, one suddenly pressing both hands against the glass observation wall",
            "a wrecked ambulance interior seen from the rear doors, bloodied medical instruments scattered across the floor and an undead paramedic strapped upright in the driver's seat",
            "an abandoned radio station broadcast booth, a decayed presenter remains seated before a live microphone, headphones fused into matted hair and the ON AIR light still glowing",
            "a forest ranger station surrounded by fog, a line of muddy barefoot prints ends at the ceiling directly above the open doorway",
            "a quarantine checkpoint after a failed evacuation, torn warning tape, overturned barriers and a grotesquely mutated infected figure emerging from a pile of discarded hazmat gear",
            "a close cinematic shot of an undead hand pushing through cracked plaster from inside a sealed wall, dust falling as several more fingers begin to appear",
            "a ruined shopping mall atrium, an infected figure stands on the upper balcony holding a flickering emergency lamp while dozens of silent silhouettes fill the lower level",
            "a hospital laundry room with industrial washers spinning by themselves, one washer door bulging outward as a bloodied hand grips the round glass",
            "a deserted ferry deck in heavy fog, soaked infected passengers stand facing the sea in perfect silence while one turns toward the camera with a split, decayed grin",
            "an abandoned underground bunker, a wall covered in tally marks and desperate warnings, a survivor's flashlight catches a fresh wet handprint appearing behind them",
            "a post-apocalyptic roadside diner, a grotesquely decayed cook stands behind the serving hatch as the kitchen lights flicker and something moves beneath the counter",
            "a ruined science museum after an outbreak, a realistic infected specimen display has broken open and the creature is now standing among the visitors' empty coats",
            "a dark stairwell viewed from above, a lone survivor looks up as a crowd of infected slowly descends every flight without making a sound",
            "a close-up practical-effects portrait of an adult female infected with torn cheek prosthetics, exposed decayed tissue, cracked lips and milky eyes, rain and grime catching the harsh side light",
            "a deserted city bus at blue dawn, an infected passenger sits alone with forehead against the window, leaving a smeared bloody trail as the bus lights switch on"
        ]
        visual_direction = (
            "maximum photorealism: uncompromising live-action outbreak horror, premium practical creature effects and grounded disaster-film cinematography. "
            "Make each image a distinct horror set-piece rather than another generic chase. Rotate between visceral body horror, grotesque undead close-ups, "
            "environmental dread, infection aftermath, claustrophobic discoveries, failed quarantine scenes, mutated creatures and psychological jump-scares. "
            "Show convincing fictional horror details: blood-smeared surfaces, torn and decayed skin prosthetics, bite wounds, bruising, grime, blackened nails, "
            "cloudy eyes, exposed creature makeup, damaged clothing and unsettling physical mutations. Keep gore clearly fictional and cinematic, never instructional. "
            "Use varied adult survivors and undead of different genders, ages (adults only), builds and silhouettes; do not make every scene a beautiful female attacker. "
            "Vary locations, weather, time of day, practical light sources, color temperature and camera distance. Use oppressive atmosphere, strong visual storytelling, "
            "realistic materials, natural anatomy, detailed practical makeup, deep shadows, film grain and high-end horror color grading. "
            "No nudity, sexual violence, children, real victims, text, logos or watermarks. Frightening, shocking and memorable."
        )

        styles = [
            "ultra-photorealistic live-action horror movie still, ARRI Alexa 65 cinema look",
            "photorealistic practical-effects creature feature, anamorphic cinema lens",
            "gritty prestige survival-horror cinematography, natural skin texture and film grain",
            "high-budget zombie thriller frame, realistic stunt choreography and physical lighting",
            "dark cinematic horror photography, documentary-level realism and shallow depth of field",
            "photorealistic night-horror lighting with terrifying close-range creature detail"
        ]
    elif style_mode == "CARTOON":
        scenes = [
            "a glamorous adult gothic zombie countess with violet twin-tails, tiny fangs and a black lace-trimmed corset dress over opaque shorts, dramatically trying to look intimidating while a tiny skeleton valet holds her broken umbrella",
            "a cute chibi vampire-zombie girl in a heart-shaped black beret and striped thigh-high socks guarding the last brain cupcake like a royal treasure, while a raven steals the cherry",
            "a stylish adult undead witch in a plum velvet corset coat and tall boots accidentally summoning a tiny army of dancing skeleton accountants instead of a demon",
            "two adorable gothic zombie girlfriends in elaborate black-and-crimson outfits posing for a dramatic moonlit selfie while a goofy ghost photobombs them with a peace sign",
            "a glamorous adult zombie queen in a jewel-toned gothic gown trying to ride a tiny shopping cart through a ruined mall, crown flying and bats cheering",
            "a cute cartoon zombie pin-up heroine with mint-green hair, black bows and opaque lace stockings serving coffee to exhausted skeleton traders in a pastel gothic cafe",
            "a dramatic adult vampire-zombie heroine in a corset jacket and layered skirt opening a treasure chest that contains one expired coupon and a tiny screaming frog",
            "a pair of stylish adult gothic undead sisters arguing over who gets the last strawberry brain macaron while a skeleton referee consults a ridiculously tiny rulebook",
            "a cute chibi undead girl dressed as a gothic maid polishing a golden crypto chart with a feather duster while the chart immediately falls off the wall",
            "an elegant adult undead geisha in a black-and-jade outfit trying to look mysterious as a tiny ghost keeps tugging her sleeve to ask where the snacks are",
            "a glamorous adult gothic valkyrie zombie posing heroically on a ruined rooftop while her tiny skeleton horse refuses to move until it gets a carrot",
            "three cute gothic zombie girls running a luxury apocalypse beauty salon for skeletons, one applying dramatic eyeliner to a skull with no eyelids",
            "an adult zombie vampire countess in a crimson velvet corset gown hosting a tea party where every guest is a skeleton and the teapot keeps serving bone broth",
            "a chibi undead girl with oversized boots and a black heart hair clip celebrating a tiny green candle while a cucumber wearing a crown steals the spotlight",
            "a stylish adult gothic zombie heroine trying to make a grand entrance through a castle door, only to discover it says PUSH in giant cartoon letters",
            "a cute cartoon witch-zombie in a lace-trimmed black dress brewing a confidence potion that turns every skeleton in the room into an overly enthusiastic motivational speaker",
            "a glamorous adult undead pirate queen in a fitted black corset and red coat dramatically pointing at a treasure map that is actually a takeaway menu",
            "a gothic zombie girl band performing on a ruined stage while the skeleton drummer loses the beat because one of his ribs is being used as a drumstick",
            "a cute chibi zombie princess in a tiny crown negotiating with a raccoon in sunglasses for the return of her stolen wallet",
            "an adult gothic zombie heroine in a stylish black-and-purple outfit trying to scare a trader, but he asks her to review his portfolio first",
            "a tiny zombie in a business suit dramatically mourning a portfolio with a flat line, while a skeleton offers tissues",
            "three goofy zombies fighting over the last cup of coffee in a ruined trading office",
            "a zombie king sitting on a throne made from broken keyboards and proudly wearing a paper crown",
            "a skeleton cashier guarding one can of beans like it is the world's greatest treasure",
            "a cartoon zombie trying to fix a broken Wi-Fi router while tiny ghosts unplug it again",
            "a goofy undead astronaut discovering a moon full of discarded computer mice",
            "a zombie chef cooking brain-shaped pancakes while a raven steals the syrup",
            "a tiny zombie riding a shopping cart through a deserted supermarket, wearing oversized sunglasses",
            "two undead roommates arguing over who sold the last brain-shaped cookie",
            "a cartoon monster bursting out of an ATM, surprised to find only one tiny coin inside",
            "a zombie influencer filming a comeback tutorial while their own arm falls off just outside the frame",
            "a skeleton refreshing a chart so hard the laptop asks for emotional boundaries",
            "a zombie day trader celebrating a green candle that turns out to be a cucumber taped to the screen",
            "a zombie accountant counting beans while a raccoon in sunglasses runs off with the wallet",
            "a dramatic undead hero kicking open a door only to find a queue for the last phone charger",
            "a skeleton explaining diversification to three crows that keep stealing the portfolio",
            "a zombie survivor finally finds a safe bunker, then discovers the password is a CAPTCHA asking it to identify all the zombies",
            "a zombie wedding where the bride throws a bouquet and every undead guest loses an arm reaching for it",
            "an exhausted survivor barricading a door with a sign saying 'Do Not Disturb' while a whole horde politely waits outside",
            "a zombie in a hazmat suit panic-buying toilet paper during the apocalypse while a skeleton calmly takes the last brain-shaped snack",
            "three zombies trying to take a group selfie, but one keeps photobombing as a detached head rolling into frame",
            "a zombie office meeting where everyone is dead inside, and one actual skeleton is the only employee showing enthusiasm",
            "a survivor opens an emergency supply crate and finds 47 charging cables, one sock, and absolutely no food",
            "a zombie trying to scare a survivor, but the survivor is more frightened by the electricity bill pinned to the bunker wall",
            "a cartoon horde queuing patiently at a drive-through window that has a sign saying 'Brains sold out — try the salad'",
            "a zombie trying to enter a seed phrase with one missing finger while the laptop politely says 'try again'",
            "three skeletons holding an emergency DAO meeting to decide who ate the last brain-shaped donut",
            "a zombie proudly showing a green candle to its friends, only for them to reveal it is a cucumber",
            "a survivor opening a legendary loot chest and finding nothing but expired coupons and a single AA battery",
            "a zombie influencer livestreaming a tutorial titled 'How to stay positive' while a meteor lands behind the bunker",
            "two undead traders arguing over a chart while a tiny dog calmly walks away with the only working laptop",
            "a zombie trying to bridge a broken wooden bridge in the apocalypse while holding a crypto wallet and looking confused",
            "a skeleton carefully diversifying its portfolio across three identical cans of beans",
        ]
        visual_direction = (
            "beautiful premium animated comedy art with a gothic-cute fashion identity: expressive adult gothic zombie heroines, "
            "adorable chibi undead sidekicks, stylish skeletons, cheeky ravens and tiny monsters. Make characters visually charming, "
            "memorable and fashion-forward, with elegant silhouettes, expressive eyes, playful fangs, dramatic hair shapes, bows, "
            "black lace details, velvet, corset-inspired fully opaque costumes, striped stockings and jewel-tone accessories. "
            "Keep all human characters unmistakably adult; sensual fashion remains tasteful and fully covered. "
            "Use polished 2D anime-cartoon illustration, premium 3D animation, cel-shaded graphic novel art and stop-motion-inspired "
            "textures in rotation. Beautiful color design: midnight black, plum, lavender, rose pink, teal, mint, crimson and gold; "
            "soft cinematic rim light, rich gradients, crisp linework, appealing shapes and excellent visual hierarchy. "
            "Every scene needs one instantly readable visual gag, expressive reaction and at least one delightful background detail. "
            "Playful spooky atmosphere, cute not childish, sophisticated not generic, no text, no logos."
        )
        styles = [
            "premium 2D gothic anime comedy illustration, elegant linework and expressive faces",
            "high-end 3D animated dark comedy film still, beautiful materials and cinematic lighting",
            "polished cel-shaded gothic graphic novel panel with vivid jewel-tone colors",
            "stylized stop-motion gothic comedy with tactile miniature sets and charming character design",
            "luxury chibi anime sticker-art aesthetic with immaculate silhouettes and expressive reactions",
            "beautiful animated feature-film concept art, rich color scripting and playful visual storytelling",
        ]

    else:
        # UNDEAD AFTER DARK: cinematic adult gothic pin-up and action-adventure heroine.
        # This remains one existing editorial category; the Viking/Ninja line is a subcategory.
        scenes = [
            "UNDEAD AFTER DARK / VIKING GODDESSES & ASIAN NINJAS: a silver-haired adult shieldmaiden with a natural curvy silhouette fights through a rain-lashed Norse longhouse, a hand axe in a believable low guard; show a three-beat cinematic triptych of the SAME heroine: human, mid-transformation, and fully undead, with identical face, hair, pendant and outfit across panels",
            "UNDEAD AFTER DARK / VIKING GODDESSES & ASIAN NINJAS: an adult Japanese kunoichi with a short black bob, violet eyes and a jade pendant escapes across a lantern-lit Kyoto rooftop while infected climb the tiles; three sequential film frames show her human, transitioning, and undead, preserving exactly the same identity and costume",
            "UNDEAD AFTER DARK / VIKING GODDESSES & ASIAN NINJAS: a blonde Scandinavian warrior woman in a daring black leather-and-fur battle outfit braces behind a broken stone pillar as infected charge a frozen fortress courtyard; cinematic three-panel sequence, same heroine in human, transitional and zombie states",
            "UNDEAD AFTER DARK / VIKING GODDESSES & ASIAN NINJAS: an adult Korean ninja with long dark braids draws a katana inside a ruined underground station as emergency lights fail; a left-to-right three-frame action sequence shows human, infection taking hold, and powerful undead form, same face and outfit",
            "UNDEAD AFTER DARK / VIKING GODDESSES & ASIAN NINJAS: a red-haired Viking shieldmaiden leaps from a burning longship onto a rain-soaked dock, axe raised in a physically plausible action pose; three connected cinematic frames portray her human, half-transformed and undead states without changing her identity",
            "UNDEAD AFTER DARK / VIKING GODDESSES & ASIAN NINJAS: an adult Japanese kunoichi in a fitted black-and-crimson ninja outfit slides beneath a closing blast door while a zombie horde breaks through behind her; three-beat triptych, same heroine and clothing in human, transition and zombie forms",
            "UNDEAD AFTER DARK / VIKING GODDESSES & ASIAN NINJAS: an Icelandic-inspired blonde warrior with braided hair and a raven pendant climbs a ruined cathedral staircase, pursued by infected; cinematic triptych with consistent face and body in human, transitional and undead states",
            "UNDEAD AFTER DARK / VIKING GODDESSES & ASIAN NINJAS: an adult Chinese-inspired blade dancer in elegant black silk, translucent outer layers and opaque coverage vaults over a neon-lit market stall as infected swarm the alley; same heroine shown in three sequential transformation states",
            "UNDEAD AFTER DARK / VIKING GODDESSES & ASIAN NINJAS: a powerful adult Viking woman with platinum braids and a sculpted leather corset outfit stands in the aftermath of a battle beside a shattered shield wall; three cinematic close-to-full-body frames reveal human, transforming and undead versions of the same woman",
            "UNDEAD AFTER DARK / VIKING GODDESSES & ASIAN NINJAS: an adult Japanese ninja heroine with expressive eyes, black mesh sleeves and a fitted tactical bodysuit with opaque intimate coverage confronts her reflection in a flooded temple mirror; the reflection reveals her transitional and undead states while her human self remains in the foreground",
            "UNDEAD AFTER DARK / VIKING GODDESSES & ASIAN NINJAS: a dark-haired Nordic berserker woman in a daring fur-trimmed leather outfit runs through a burning village carrying a short seax dagger; sequential triptych shows the same heroine before infection, during the change, and after becoming undead",
            "UNDEAD AFTER DARK / VIKING GODDESSES & ASIAN NINJAS: an adult Japanese kunoichi in a short layered combat skirt, thigh-high boots and translucent sleeves over secure opaque coverage makes a controlled katana draw in a rain-soaked pagoda corridor; three sequential states of the same heroine, human to transition to zombie",
            "UNDEAD AFTER DARK / CINEMATIC HEROINE: a beautiful adult silver-blonde survivor with luminous violet eyes, a small cheek scar and a jade pendant fights her way through a collapsed metro tunnel in a fitted black leather jacket, daring but fully covered fashion layers and bare legs; show the same heroine across human, transitional and undead states in a coherent three-frame action-film triptych",
            "UNDEAD AFTER DARK / CINEMATIC HEROINE: an adult heroine in a black lace-up leather outfit and sheer flowing outer robe escapes a ruined gothic hotel through a shattered ballroom, pursued by infected; same face, hair, pendant and clothing across three transformation stages",
            "UNDEAD AFTER DARK / CINEMATIC HEROINE: a curvy adult survivor with dark auburn hair and violet eyes holds a defensive stance at a barricaded rooftop door as a green outbreak flare lights the skyline; cinematic triptych of human, half-infected and undead states, one consistent character",
            "UNDEAD AFTER DARK / CINEMATIC HEROINE: an adult woman with silver hair and a black tactical corset jacket crawls through a damaged ventilation passage, then emerges onto a rain-soaked rooftop as the infection transforms her; three connected action stills, same heroine and believable physical continuity",
            "UNDEAD AFTER DARK / CINEMATIC HEROINE: an adult survivor in a daring dark-romance outfit with a translucent cape, opaque fitted top, short battle skirt and bare legs crosses a ruined cathedral nave while infected silhouettes close in; same heroine shown in human, transitional and zombie states",
            "UNDEAD AFTER DARK / CINEMATIC HEROINE: an adult woman with a naturally full feminine figure and platinum braids reloads a flare pistol behind a wrecked ambulance, her expression changing from focused human resolve to eerie undead calm across three cinematic panels",
            "UNDEAD AFTER DARK / CINEMATIC HEROINE: an adult heroine in black lace, leather harness details, thigh-high stockings and a flowing crimson coat descends a fire escape into a neon-lit outbreak district; a three-frame visual story follows her human, transition and undead states",
            "UNDEAD AFTER DARK / CINEMATIC HEROINE: an adult woman with a short raven bob, jade earrings and a fitted black leather outfit confronts a newly infected version of herself in a shattered train-car window; one coherent triptych with matching facial identity and costume"
        ]
        visual_direction = (
            "Premium photorealistic live-action UNDEAD AFTER DARK: a cinematic dark-romance survival-action film, not a static lingerie catalogue or studio pin-up. "
            "Every image must tell a readable moment from a dangerous adventure: pursuit, escape, ambush, combat, infiltration, discovery, rescue, betrayal, or the instant an infection changes the heroine. "
            "The heroine is unmistakably an adult woman age 25+ with a beautiful expressive face, naturally full and curvy feminine figure, realistic proportions, confident presence and a memorable silhouette. "
            "WARDROBE: push sensual gothic fashion as far as tasteful non-explicit editorial styling allows: sheer and translucent lace, mesh sleeves, see-through outer layers, open silk robes, daring necklines, off-shoulder cuts, fitted leather, corset-inspired tops, garters, thigh-high stockings, short battle skirts, high slits, bare legs and full-length head-to-toe framing. "
            "Use opaque coverage over breasts and intimate areas; no visible nipples, areolae, genitals or pubic area. Clothes may look extremely daring, minimal and nearly transparent while remaining securely non-explicit. "
            "Do not default to the same black lingerie set. Rotate recognizable wardrobe families: gothic lace and silk, leather survivor gear, Viking leather-and-fur battle fashion, East Asian ninja layers, translucent ceremonial robes, armored corset pieces, and post-apocalyptic streetwear. "
            "VIKING GODDESSES & ASIAN NINJAS is a real subcategory within UNDEAD AFTER DARK, not a separate top-level style. Alternate adult Nordic/Scandinavian shieldmaidens and adult Japanese, Korean or Chinese-inspired kunoichi. Give each a culturally coherent hairstyle, accessories, weapon, environment and costume; avoid mixing random cultural props. "
            "THREE-STAGE HEROINE CONTINUITY: render a cinematic three-panel sequence or three clearly connected film frames, read left-to-right as HUMAN, TRANSITION, ZOMBIE. The same adult heroine must be unmistakably recognizable in all three: identical face, age, hairstyle, body shape, signature pendant or scar, and the same base outfit. HUMAN is fully alive and beautiful; TRANSITION shows infection visibly spreading through eyes, veins and skin while she is still recognizably herself; ZOMBIE is a striking undead evolution that retains her identity, not a different monster. Do not create three unrelated women. Do not add written labels, captions, borders or graphic-design typography. "
            "ACTION AND STORY: compose each as a frame from a high-budget adventure or action film. Show movement, stakes, a clear objective, environmental storytelling and a believable physical action. Use varied settings such as ruined Kyoto alleys, rain-dark temples, abandoned metro tunnels, Norse longhouses, frozen fortresses, burning villages, survivor hideouts, gothic hotels and overgrown city rooftops. The heroine should interact with the environment rather than simply stand and pose. "
            "WEAPONS AND ANATOMY: choose one culturally and physically appropriate weapon when the scene calls for it: Viking axe, seax, spear, Norse sword, katana, naginata, yumi bow or kunai. Show a natural secure grip, believable weight and correct weapon orientation. Keep anatomy realistic: two arms, two hands, five fingers per visible hand, two legs and natural joints. Avoid duplicated limbs, fused fingers, impossible grips, distorted torsos and broken poses. "
            "CAMERA: prioritize full-body or near-full-body framing, head-to-toe visibility, bare legs when wardrobe allows, visible feet where practical, and a readable face. Use cinematic 35mm or 50mm action-film perspective, dynamic but physically plausible camera placement, natural depth of field, practical lighting, rain, smoke, sparks, dust and film grain. Vary camera distance and angle; do not force the same side-profile pose every time. "
            "Photographic realism is mandatory: natural skin texture, lifelike eyes, detailed hair, realistic cloth transparency, leather grain, metal wear and grounded practical creature makeup. No anime, cartoon, plastic CGI skin, exaggerated anatomy, explicit nudity, sexual activity, sexual violence, children, text, logos or watermarks."
        )
        styles = [
            "ultra-photorealistic high-budget survival-action film still, ARRI Alexa 65, anamorphic lens and practical lighting",
            "prestige dark-fantasy adventure movie frame, full-body character continuity and natural film grain",
            "photorealistic gothic action-thriller sequence, rain-soaked locations and realistic stunt cinematography",
            "luxury dark-romance fashion editorial fused with a live-action zombie survival film",
            "cinematic Japanese-Nordic dark fantasy, realistic costumes, dramatic practical light and 35mm film texture",
            "high-end live-action creature-feature transformation scene, lifelike skin, practical makeup and atmospheric depth"
        ]
    wardrobe_direction = ""
    if style_mode == "PHOTO_PINUP":
        # Rotate the After Dark subcategory and keep the three-state heroine concept central.
        wardrobe_direction = random.choice([
            "SUBCATEGORY: VIKING GODDESSES & ASIAN NINJAS — adult Nordic shieldmaiden, translucent black mesh sleeves, daring leather corset-inspired top with opaque coverage, short layered battle skirt, bare legs, thigh-high boots, fur and raven details",
            "SUBCATEGORY: VIKING GODDESSES & ASIAN NINJAS — adult Japanese kunoichi, fitted black-and-crimson ninja layers, sheer sleeves, high-cut but fully covered silhouette, bare legs, thigh-high boots, katana and jade accents",
            "SUBCATEGORY: VIKING GODDESSES & ASIAN NINJAS — adult Korean-inspired kunoichi, dark silk wrap top with opaque coverage, translucent trailing panels, short combat skirt, bare legs, practical shin guards and twin short blades",
            "SUBCATEGORY: VIKING GODDESSES & ASIAN NINJAS — adult Scandinavian warrior woman, open fur-edged mantle, fitted leather corset armor with secure coverage, short battle skirt, bare legs, braided platinum hair and a hand axe",
            "SUBCATEGORY: VIKING GODDESSES & ASIAN NINJAS — adult Icelandic-inspired shieldmaiden, deep-oxblood leather, sheer cloak, engraved belt, short layered skirt, bare legs, thigh-high boots and a Norse seax",
            "SUBCATEGORY: VIKING GODDESSES & ASIAN NINJAS — adult Japanese ninja, translucent black outer robe over opaque fitted combat lingerie, bare legs, arm wraps, tabi-inspired boots and a controlled katana draw",
            "SUBCATEGORY: CINEMATIC HEROINE — black lace-up leather jacket over a daring opaque top, short battle skirt, bare legs, thigh-high stockings, jade pendant and silver-blonde hair",
            "SUBCATEGORY: CINEMATIC HEROINE — translucent crimson silk robe over secure black lace-and-leather outfit, open shoulders, garter details, bare legs and practical survivor boots",
            "SUBCATEGORY: CINEMATIC HEROINE — sheer mesh sleeves, fitted leather corset top with opaque coverage, short tactical skirt, bare legs, belt, gloves and a weathered shoulder holster",
            "SUBCATEGORY: CINEMATIC HEROINE — black velvet and lace fashion layers, daring neckline, opaque intimate coverage, thigh-high stockings, bare legs and a flowing torn cloak",
            "SUBCATEGORY: CINEMATIC HEROINE — fitted dark tactical bodysuit with sheer panels only over non-intimate areas, open leather jacket, bare legs, utility belt and combat boots",
            "SUBCATEGORY: CINEMATIC HEROINE — elegant gothic survivor dress with a high slit, translucent sleeves, secure opaque lining, bare legs, leather harness accents and practical boots"
        ])

        # Keep the selected wardrobe family and scene family consistent.
        selected_subcategory = wardrobe_direction.split(" —", 1)[0].replace("SUBCATEGORY: ", "")
        scenes = [
            scene for scene in scenes
            if scene.startswith("UNDEAD AFTER DARK / " + selected_subcategory + ":")
        ]
        if not scenes:
            raise RuntimeError(
                f"No scenes configured for UNDEAD AFTER DARK subcategory: {selected_subcategory}"
            )


    if style_mode == "HORROR":
        composition = random.choice([
            "extreme close-up creature reveal with a second horror detail reflected in glass behind it",
            "wide establishing shot of an abandoned outbreak site, tiny human silhouette dwarfed by the environment",
            "overhead surveillance-camera angle showing a disturbing pattern of bodies and one figure out of place",
            "claustrophobic first-person flashlight view into a sealed room",
            "symmetrical centered composition in a long institutional corridor with one impossible detail at the far end",
            "low-angle shot looking up from floor level at a towering mutated infected",
            "forensic evidence-style close shot of a contaminated object with the infected threat softly visible behind",
            "silhouette framed by a doorway, backlit by a failing emergency lamp",
            "reflection shot in a cracked mirror where the reflected threat does not match the room",
            "long-lens view through rain-streaked glass, compressed layers of abandoned vehicles and distant infected",
            "macro practical-effects portrait focused on decayed skin, cloudy eye and torn creature prosthetics",
            "wide anamorphic cinema frame with oppressive negative space and a single infected figure",
        ])
    elif style_mode == "PHOTO_PINUP":
        composition = random.choice([
            "cinematic three-panel transformation triptych, same heroine left-to-right in human, transitional and zombie states, full-length head-to-toe in every panel",
            "wide 35mm action-film frame with the heroine moving through the environment, full body and bare legs visible, transformation continuity expressed through a fractured reflection",
            "three sequential live-action movie stills arranged as one seamless horizontal triptych, same face and costume, human to infected transition to undead",
            "dynamic full-body stunt frame, heroine vaulting over debris with both legs visible, face readable, practical motion and believable anatomy",
            "full-length 50mm cinematic character frame in rain and neon, heroine in an action-ready stance, complete silhouette and environment visible",
            "medium-wide adventure-film frame with the heroine interacting with a weapon and obstacle, head-to-toe composition and clear story stakes",
            "three connected cinematic frames with consistent character identity, each panel showing a distinct stage of the same transformation",
            "low but natural 35mm camera angle, full figure from head to boots, dramatic rooftop escape and practical city lighting"
        ])
    elif style_mode == "CARTOON":
        composition = random.choice([
            "polished animated feature-film wide shot with the visual gag instantly readable",
            "expressive medium shot with the main character and one funny background detail",
            "dynamic comic-book action panel with clear silhouettes and exaggerated but clean poses",
            "premium 3D animation frame with a playful low-angle camera and rich gothic set dressing",
            "centered character scene with strong visual hierarchy and a readable comedic reaction",
        ])
    else:
        composition = random.choice([
            "extreme close-up creature reveal with a second horror detail reflected in glass behind it",
            "wide establishing shot of an abandoned outbreak site, tiny human silhouette dwarfed by the environment",
            "overhead surveillance-camera angle showing a disturbing pattern of bodies and one figure out of place",
            "claustrophobic first-person flashlight view into a sealed room",
            "symmetrical centered composition in a long institutional corridor with one impossible detail at the far end",
            "low-angle shot looking up from floor level at a towering mutated infected",
            "forensic evidence-style close shot of a contaminated object with the infected threat softly visible behind",
            "silhouette framed by a doorway, backlit by a failing emergency lamp",
            "reflection shot in a cracked mirror where the reflected threat does not match the room",
            "long-lens view through rain-streaked glass, compressed layers of abandoned vehicles and distant infected",
            "macro practical-effects portrait focused on decayed skin, cloudy eye and torn creature prosthetics",
            "wide anamorphic cinema frame with oppressive negative space and a single infected figure",
        ])
    chosen_scene = choose_fresh_scene(style_mode, scenes)
    if style_mode == "PHOTO_PINUP":
        # Classify the heroine from the scene description, not the shared category heading
        # ("VIKING GODDESSES & ASIAN NINJAS"), which would otherwise match every scene.
        scene_detail = chosen_scene.split(": ", 1)[-1].lower()
        if any(term in scene_detail for term in ("kunoichi", "ninja", "japanese", "korean", "chinese", "blade dancer")):
            wardrobe_direction = random.choice([
                "SUBCATEGORY: VIKING GODDESSES & ASIAN NINJAS — adult Japanese kunoichi, fitted black-and-crimson ninja layers, sheer sleeves, fully covered daring silhouette, bare legs, thigh-high boots, katana and jade accents",
                "SUBCATEGORY: VIKING GODDESSES & ASIAN NINJAS — adult Korean-inspired kunoichi, dark silk wrap top with opaque coverage, translucent trailing panels, short combat skirt, bare legs, shin guards and twin short blades",
                "SUBCATEGORY: VIKING GODDESSES & ASIAN NINJAS — adult Japanese ninja, translucent black outer robe over opaque fitted combat outfit, bare legs, arm wraps, tabi-inspired boots and a controlled katana draw",
            ])
        elif any(term in scene_detail for term in ("shieldmaiden", "viking", "norse", "scandinavian", "icelandic", "berserker")):
            wardrobe_direction = random.choice([
                "SUBCATEGORY: VIKING GODDESSES & ASIAN NINJAS — adult Nordic shieldmaiden, translucent black mesh sleeves, daring leather corset-inspired top with opaque coverage, short layered battle skirt, bare legs, thigh-high boots, fur and raven details",
                "SUBCATEGORY: VIKING GODDESSES & ASIAN NINJAS — adult Scandinavian warrior woman, open fur-edged mantle, fitted leather corset armor with secure coverage, short battle skirt, bare legs, braided platinum hair and a hand axe",
                "SUBCATEGORY: VIKING GODDESSES & ASIAN NINJAS — adult Icelandic-inspired shieldmaiden, deep-oxblood leather, sheer cloak, engraved belt, short layered skirt, bare legs, thigh-high boots and a Norse seax",
            ])
    prompt = (
        "Create a completely new original ZombieCash image. "
        "Editorial category: " + ("UNDEAD AFTER DARK" if style_mode == "PHOTO_PINUP" else style_mode) + ". "
        "Scene: " + chosen_scene + ". Visual direction: " + visual_direction + ". "
        "Art style: " + random.choice(styles) + ". Camera: " + composition + ". "
        "Make every generation visually distinct from recent posts. Vary scene, location, character identity, hairstyle, wardrobe family, weapon, action, camera angle, lighting and weather. "
        "For PHOTO_PINUP, treat the chosen Viking/Ninja direction as a subcategory inside UNDEAD AFTER DARK, never as a new top-level posting category. "
        "For PHOTO_PINUP, the same heroine must appear in three clearly connected states: HUMAN, TRANSITION and ZOMBIE. Keep her face, hair, body shape, signature pendant or scar and base outfit consistent across all panels. "
        "The three states must read as a story progression, not three unrelated models or three static glamour poses. Build a scene with action, danger, movement and a clear adventure-film moment. "
        "ANATOMY QUALITY CONTROL: natural human anatomy, exactly two arms, two hands, two legs and two feet; five fingers on each visible hand; physically plausible joints, weapon grips, body balance and movement. Never create extra or fused limbs, duplicated hands, broken wrists, malformed feet or impossible poses. "
        "For HORROR/NIGHTMARE, maintain uncompromising live-action outbreak horror, practical creature effects and adult-only scenes. No sexualized violence, no children, no text or watermarks. "
        "For CARTOON, retain the established gothic comedy identity, one readable visual gag and polished animated illustration. "
        "For PHOTO_PINUP/UNDEAD AFTER DARK, maximize tasteful non-explicit sensual fashion: translucent lace, sheer mesh, flowing transparent outer layers, open silk, daring necklines, corset-inspired leather, garters, thigh-highs, short battle skirts, high slits and bare legs. Prefer full-length head-to-toe framing so the complete outfit, legs and boots are visible. Keep breasts and intimate areas securely covered by opaque fabric; no visible nipples, areolae, genitals or pubic area, and no explicit sexual activity. "
        "After Dark heroine: unmistakably adult 25+, naturally beautiful, expressive, confident and naturally curvy with realistic proportions. Avoid caricatured anatomy and plastic beauty-filter skin. "
        "Wardrobe variation for this image: " + wardrobe_direction + ". "
        "When Viking/Ninja subcategory is selected, alternate Nordic shieldmaidens and East Asian kunoichi. Match weapon, clothing, hair, architecture and accessories to the selected cultural direction. "
        "ZombieCash atmosphere: post-apocalyptic gothic luxury, charcoal grey, black, muted jade and restrained crimson, rain, smoke, sparks, ruined temples, longhouses, rooftops, underground stations and survivor hideouts. "
        "Use live-action cinematic photography, realistic skin pores, detailed hair, believable cloth transparency, leather grain, worn metal, practical lighting, film grain and natural depth of field. No anime, cartoon, CGI-plastic skin, explicit nudity, sexual violence, children, text, logos or watermarks. "
        "ZombieCash branding must never be misspelled. If readable lettering appears, it must be exactly '$ZOMBCASH'; if uncertain, leave the garment blank rather than generating gibberish."
    )

    return prompt, chosen_scene
