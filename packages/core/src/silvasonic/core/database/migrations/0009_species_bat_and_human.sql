-- 0009: move BirdNET Chiroptera rows from 'mammal' to 'bat' and human rows
-- from record_type 'species' to 'sound_class' (milestone v0.16.0 Phase 4,
-- ADR-0046 §6).
--
-- BirdNET+ V3.0's label tables name only the class Mammalia, so bats were
-- stored as category 'mammal'. Matching the genus (first token of
-- scientific_name) against silvasonic.core.schemas.species.CHIROPTERA_GENERA
-- moves only Chiroptera rows from 'mammal' to 'bat' and leaves every other
-- column and row untouched (including rows of the bats worker, which already
-- have category 'bat').
--
-- Homo sapiens was stored with category 'human' and record_type 'species',
-- while /stats/categories classifies 'human' as a sound class; setting
-- record_type = 'sound_class' aligns stored rows with record_type_of('human').

UPDATE species
    SET category = 'bat'
    WHERE category = 'mammal'
        AND substr(
            trim(scientific_name),
            1,
            instr(trim(scientific_name) || ' ', ' ') - 1
        ) IN (
            'Austronomus',
            'Chalinolobus',
            'Cnephaeus',
            'Desmodus',
            'Eidolon',
            'Epomophorus',
            'Epomops',
            'Eumops',
            'Gardnerycteris',
            'Hipposideros',
            'Hypsignathus',
            'Mimon',
            'Myotis',
            'Neoeptesicus',
            'Nyctalus',
            'Peropteryx',
            'Pteronotus',
            'Pteropus',
            'Rhogeessa',
            'Rhynchonycteris',
            'Rousettus',
            'Saccopteryx',
            'Vespadelus',
            'Vespertilio'
        );

UPDATE species
    SET record_type = 'sound_class'
    WHERE category = 'human'
        AND record_type = 'species';
