# Saving Tapo event clips automatically

Tapo SD-card footage is not deleted immediately, so the simplest reliable
approach is a periodic sweep rather than reacting to each ring/motion event.

The `tapo_cloud.download_recent_clips` service searches the camera's SD-card
index for finished recordings from the recent past, downloads any that are not
already cached, and remuxes them to clean MP4s (video + AAC audio) under
`<config>/media/tapo_cloud/`. They appear in the normal Tapo Cloud media
browser under each camera's **Recorded clips** for that date, so they're
playable from a phone or PC.

## Only new recordings, never history

Each device gets a persistent **tracking boundary**: the moment it was first
seen by the integration. Only recordings that finished *after* that boundary
are ever downloaded. Pre-existing SD-card history stays on the card and is
never backfilled, and the boundary is stored in Home Assistant's storage so a
restart does not reset it to "now" and orphan recordings made while HA was
down.

To deliberately pull older footage as well, set the `include_past` flag (both
services support it):

```yaml
service: tapo_cloud.download_recent_clips
data:
  lookback: 86400        # last 24 hours
  include_past: true     # override the boundary
```

## Recommended: every-two-minute sweep

```yaml
alias: Save Tapo SD clips every 2 minutes
description: Copy finished Tapo SD-card recordings into Home Assistant.
mode: single
trigger:
  - platform: time_pattern
    minutes: "/2"
    seconds: 0
action:
  - service: tapo_cloud.download_recent_clips
    data:
      lookback: 900
```

`lookback: 900` checks the last 15 minutes. The overlap means a clip that was
still being written on one pass is found finished on a later pass. The service
fires `tapo_cloud_clips_synced` with a `count` and the list of clips; already
cached clips are skipped, so repeated sweeps don't re-download them.

Use `device_id` to limit the sweep to one camera/doorbell; omit it to sweep all
configured Tapo cameras.

## Alternative: download on the event itself

`save_event_clip` pulls the recording around a specific doorbell ring or
motion/person detection. It waits up to `wait` seconds for the segment to be
indexed and finished, so it can be used when you want the clip sooner.

```yaml
alias: Save Tapo event clip from SD card
mode: queued
max: 10
trigger:
  - platform: state
    entity_id:
      - event.front_doorbell_doorbell
      - event.front_camera_detection
condition:
  - condition: template
    value_template: "{{ trigger.to_state.state not in ['unknown', 'unavailable'] }}"
action:
  - service: tapo_cloud.save_event_clip
    target:
      entity_id: "{{ trigger.entity_id }}"
    data:
      timestamp: "{{ trigger.to_state.attributes.timestamp or trigger.to_state.state }}"
      event_type: "{{ trigger.to_state.attributes.event_type }}"
      before: 5
      after: 15
      wait: 30
```

It fires `tapo_cloud_event_clip_saved` with `status` (`saved` or `not_found`),
`device_id`, `event_type`, `clip_start/end`, `path` and a `media_content_id`
you can hand to `media_player.play_media`. `not_found` carries `reason`
(`no_recording`, or `older_than_tracking` when the clip predates the tracking
boundary — pass `include_past: true` to fetch those too).

## Using device targets instead of device_id

Both services accept Home Assistant device targets, so you don't need to know
the long Tapo device ID. You can use `target.device_id` (from the device
registry) or `target.entity_id`:

```yaml
alias: Save Tapo event clip using device target
mode: queued
max: 10
trigger:
  - platform: state
    entity_id:
      - event.front_doorbell_doorbell
      - event.front_camera_detection
condition:
  - condition: template
    value_template: "{{ trigger.to_state.state not in ['unknown', 'unavailable'] }}"
action:
  - service: tapo_cloud.save_event_clip
    target:
      device_id: "{{ trigger.to_state.device_id }}"
    data:
      timestamp: "{{ trigger.to_state.attributes.timestamp or trigger.to_state.state }}"
      event_type: "{{ trigger.to_state.attributes.event_type }}"
      before: 5
      after: 15
      wait: 30
```

The service resolves the Tapo device ID from the device registry automatically.
This is cleaner than manually specifying `device_id: 803C3E...` in the data
section.

## Optional: notify when the sweep saves something

```yaml
alias: Tapo clips saved
trigger:
  - platform: event
    event_type: tapo_cloud_clips_synced
condition:
  - condition: template
    value_template: "{{ trigger.event.data.count > 0 }}"
action:
  - service: notify.persistent_notification
    data:
      title: Tapo clips saved
      message: "{{ trigger.event.data.count }} new clip(s) are in the media browser."
      notification_id: tapo_clips_synced
```
