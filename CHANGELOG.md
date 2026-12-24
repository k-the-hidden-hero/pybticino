# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Initial project setup based on pyatmo structure.
- Optional session persistence hook (`pybticino.persistence`): with a
  `session_persistence` provided, `SignalingClient` saves every session it
  opens or answers, clears a record on a clean terminate, and on each connect
  terminates persisted sessions it no longer holds (younger than
  `orphan_session_max_age`, default 300 s), so an unclean stop does not leave
  a bridge peer slot occupied past the cleanup window. Without the hook,
  behavior is unchanged.
