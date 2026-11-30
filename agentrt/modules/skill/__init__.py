# SPDX-FileCopyrightText: 2025-2026 SPHARX Ltd.
# SPDX-License-Identifier: AGPL-3.0-or-later OR Apache-2.0

# AgentRT Python SDK - Skill Management Module
# Version: 0.1.21
# Last updated: 2026-03-24

"""
Skill management module for AgentRT SDK.

Provides skill registration, loading, execution, unloading, and validation operations.

Corresponds to Go SDK: modules/skill/manager.go
"""

from .manager import SkillManager, SkillExecuteRequest

__all__ = ["SkillManager", "SkillExecuteRequest"]
