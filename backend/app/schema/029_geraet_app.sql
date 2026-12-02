-- Geräteart app (KW-26): eine eigene App am Rechner meldet sich einmal mit Name und Passwort an und wird so ein
-- gekoppeltes Gerät, immer an diese App gebunden (Spalte app aus 021). Die Prüfregel aus 018 kennt nur webapp und
-- browser; sie wird nur ersetzt, solange sie app noch nicht zulässt. Vorhandene Geräte bleiben, wie sie sind (die neue
-- Regel lässt alles zu, was die alte zuließ).
-- Rückweg: ein älterer Stand startet mit der neuen Regel weiter, kennt aber die Art app nicht; vorher die Geräte
-- dieser Art trennen (docs/SYNC.md, Apps am Rechner).

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'geraet'::regclass AND conname = 'geraet_art_check'
          AND pg_get_constraintdef(oid) LIKE '%''app''%'
    ) THEN
        ALTER TABLE geraet DROP CONSTRAINT IF EXISTS geraet_art_check;
        ALTER TABLE geraet ADD CONSTRAINT geraet_art_check CHECK (art IN ('webapp', 'browser', 'app'));
    END IF;
END $$;
