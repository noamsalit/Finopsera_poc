-- Tagging rail: how sure the tagger was, and whether they flagged the session.
--
-- Confidence is stored because a tagger's own uncertainty is signal. A bucket
-- picked while "guessing" should not be weighted the same as one picked while
-- "sure" when this data becomes ground truth for evaluating the classifiers --
-- and without the column we would have no way to tell them apart later.
--
-- "can_t_tell" is a legitimate activity_bucket value, not a missing one: it
-- records that a human read the transcript and could not determine the work,
-- which is a different and more useful fact than never having been tagged.

alter table session_tags add column if not exists confidence text;
alter table session_tags add column if not exists flagged boolean not null default false;

comment on column session_tags.confidence is
  'sure | fairly | guessing -- the tagger''s own certainty, not the model''s';
comment on column session_tags.flagged is
  'tagger marked this session as needing a second look';
