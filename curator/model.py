#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Одна запись — один пост канала в том виде, в котором он проходит весь конвейер."""
from dataclasses import dataclass


@dataclass
class Post:
    channel_id: int            # id канала в Telegram (для каналов: -100…)
    msg_id: int                # номер поста внутри канала
    date: int                  # unix time
    text: str = ""
    has_media: bool = False
    media_type: str = ""       # photo / video / document …
    fwd_from: str = ""         # откуда репост, если это репост
    link: str = ""
    is_service: bool = False   # служебное сообщение (закреп, скрытие кнопок и т.п.)
