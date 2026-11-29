-- Speicherklassen (KW-17): Je Block steht fest, in welchem Pool er liegt. haupt ist der bisherige Objekt-Pool
-- (Tabelle speicherort), schnell ein zweiter auf der SSD. Bestehende Blöcke liegen alle auf haupt.
ALTER TABLE blob ADD COLUMN IF NOT EXISTS ort text NOT NULL DEFAULT 'haupt';

DO $$ BEGIN
    ALTER TABLE blob ADD CONSTRAINT blob_ort_gueltig CHECK (ort IN ('haupt', 'schnell'));
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

-- Pool der Klasse schnell (genau eine Zeile), mit eigener Marke wie speicherort: nur wenn die Marken-Datei passt, ist
-- bewiesen, dass die richtige Platte da ist.
CREATE TABLE IF NOT EXISTS schnellspeicher (
    id           integer PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    pfad         text NOT NULL,
    marker       text NOT NULL,
    geaendert_am timestamptz NOT NULL DEFAULT now()
);

-- Wunschzustand des Umzugs zwischen den Klassen; laeuft heißt: nach einem Neustart weitermachen.
CREATE TABLE IF NOT EXISTS speicher_umzug (
    id           integer PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    zustand      text NOT NULL CHECK (zustand IN ('laeuft', 'pausiert')),
    geaendert_am timestamptz NOT NULL DEFAULT now()
);
