// ---------------- DAILY SCHEDULE ----------------

const scheduleDate = document.getElementById('scheduleDate');
const scheduleHours = document.getElementById('scheduleHours');
const scheduleCreateEventBtn = document.getElementById('scheduleCreateEventBtn');
const monthCalendarTitle = document.getElementById('monthCalendarTitle');
const monthCalendarGrid = document.getElementById('monthCalendarGrid');
const monthCalendarPrev = document.getElementById('monthCalendarPrev');
const monthCalendarNext = document.getElementById('monthCalendarNext');
const CALENDAR_API_BASE = API_BASE;

let draggedHour = null;
let currentSlotsByHour = {};
let scheduleRenderSeq = 0;
let selectedDate = new Date();
let monthCursor = new Date(selectedDate.getFullYear(), selectedDate.getMonth(), 1);
let monthActivityCountByIso = {};
let monthFeaturedCountByIso = {};

async function loadMonthSummary() {
  const year = monthCursor.getFullYear();
  const month = monthCursor.getMonth() + 1;
  const res = await fetch(`${CALENDAR_API_BASE}/calendar/month-summary?year=${year}&month=${month}`);
  if (!res.ok) {
    throw new Error(await res.text());
  }
  const payload = await res.json();
  const next = {};
  const nextFeatured = {};
  (payload.days || []).forEach(d => {
    next[d.day] = Number(d.items_count) || 0;
    nextFeatured[d.day] = Number(d.featured_count) || 0;
  });
  monthActivityCountByIso = next;
  monthFeaturedCountByIso = nextFeatured;
}

async function refreshMonthCalendar() {
  try {
    await loadMonthSummary();
  } catch (err) {
    console.error('Error loading month summary:', err);
    monthActivityCountByIso = {};
    monthFeaturedCountByIso = {};
  }
  renderMonthCalendar();
}

function renderMonthCalendar() {
  if (!monthCalendarTitle || !monthCalendarGrid) return;

  const year = monthCursor.getFullYear();
  const month = monthCursor.getMonth();
  const today = new Date();
  const todayIso = toIsoDate(today);
  const selectedIso = toIsoDate(selectedDate);

  monthCalendarTitle.textContent = monthCursor.toLocaleDateString('en-US', {
    month: 'long',
    year: 'numeric'
  });

  monthCalendarGrid.innerHTML = '';

  const firstDay = new Date(year, month, 1);
  const firstDayMondayIndex = (firstDay.getDay() + 6) % 7;
  const daysInMonth = new Date(year, month + 1, 0).getDate();
  const prevMonthDays = new Date(year, month, 0).getDate();

  for (let i = 0; i < firstDayMondayIndex; i++) {
    const dayNumber = prevMonthDays - firstDayMondayIndex + i + 1;
    const cellDate = new Date(year, month - 1, dayNumber);
    const cellIso = toIsoDate(cellDate);

    const cell = document.createElement('div');
    cell.className = 'month-day other-month';
    cell.textContent = String(dayNumber);

    if ((monthFeaturedCountByIso[cellIso] || 0) > 0) {
      cell.classList.add('has-featured');
      cell.title = `${monthFeaturedCountByIso[cellIso]} featured`;
    } else if ((monthActivityCountByIso[cellIso] || 0) > 0) {
      cell.classList.add('has-activity');
      cell.title = `${monthActivityCountByIso[cellIso]} item(s)`;
    }

    cell.addEventListener('click', () => {
      selectedDate = cellDate;
      monthCursor = new Date(cellDate.getFullYear(), cellDate.getMonth(), 1);
      refreshMonthCalendar().then(() => renderSchedule());
    });

    monthCalendarGrid.appendChild(cell);
  }

  for (let day = 1; day <= daysInMonth; day++) {
    const cell = document.createElement('div');
    cell.className = 'month-day';
    cell.textContent = String(day);
    const cellDate = new Date(year, month, day);
    const cellIso = toIsoDate(cellDate);

    if (cellIso === todayIso) {
      cell.classList.add('today');
    }
    if (cellIso === selectedIso) {
      cell.classList.add('selected');
    }
    if ((monthFeaturedCountByIso[cellIso] || 0) > 0) {
      cell.classList.add('has-featured');
      cell.title = `${monthFeaturedCountByIso[cellIso]} featured`;
    } else if ((monthActivityCountByIso[cellIso] || 0) > 0) {
      cell.classList.add('has-activity');
      cell.title = `${monthActivityCountByIso[cellIso]} item(s)`;
    }

    cell.addEventListener('click', () => {
      selectedDate = cellDate;
      renderMonthCalendar();
      renderSchedule();
    });

    monthCalendarGrid.appendChild(cell);
  }

  const totalCells = monthCalendarGrid.children.length;
  const trailing = (7 - (totalCells % 7)) % 7;
  for (let i = 1; i <= trailing; i++) {
    const cellDate = new Date(year, month + 1, i);
    const cellIso = toIsoDate(cellDate);

    const cell = document.createElement('div');
    cell.className = 'month-day other-month';
    cell.textContent = String(i);

    if ((monthFeaturedCountByIso[cellIso] || 0) > 0) {
      cell.classList.add('has-featured');
      cell.title = `${monthFeaturedCountByIso[cellIso]} featured`;
    } else if ((monthActivityCountByIso[cellIso] || 0) > 0) {
      cell.classList.add('has-activity');
      cell.title = `${monthActivityCountByIso[cellIso]} item(s)`;
    }

    cell.addEventListener('click', () => {
      selectedDate = cellDate;
      monthCursor = new Date(cellDate.getFullYear(), cellDate.getMonth(), 1);
      refreshMonthCalendar().then(() => renderSchedule());
    });

    monthCalendarGrid.appendChild(cell);
  }
}

function toIsoDate(dateObj) {
  const yyyy = dateObj.getFullYear();
  const mm = String(dateObj.getMonth() + 1).padStart(2, '0');
  const dd = String(dateObj.getDate()).padStart(2, '0');
  return `${yyyy}-${mm}-${dd}`;
}

function toLocalIsoDateTime(dateObj) {
  const yyyy = dateObj.getFullYear();
  const mm = String(dateObj.getMonth() + 1).padStart(2, '0');
  const dd = String(dateObj.getDate()).padStart(2, '0');
  const hh = String(dateObj.getHours()).padStart(2, '0');
  const mi = String(dateObj.getMinutes()).padStart(2, '0');
  const ss = String(dateObj.getSeconds()).padStart(2, '0');
  return `${yyyy}-${mm}-${dd}T${hh}:${mi}:${ss}`;
}

function parseHourMinute(raw) {
  const m = String(raw || '').trim().match(/^(\d{1,2}):(\d{2})$/);
  if (!m) return null;
  const hour = Number(m[1]);
  const minute = Number(m[2]);
  if (hour < 0 || hour > 23 || minute < 0 || minute > 59) return null;
  return { hour, minute };
}

function getSelectedDayIso() {
  return toIsoDate(selectedDate);
}

async function loadActivities() {
  const day = getSelectedDayIso();
  const res = await fetch(`${CALENDAR_API_BASE}/calendar/day?day=${encodeURIComponent(day)}`);
  if (!res.ok) {
    throw new Error(await res.text());
  }

  const payload = await res.json();
  const slotsByHour = {};
  (payload.slots || []).forEach(slot => {
    const items = Array.isArray(slot.items)
      ? slot.items.slice().sort((a, b) => (a.start_minute ?? 0) - (b.start_minute ?? 0))
      : (slot.item ? [slot.item] : []);

    slotsByHour[slot.hour] = slot;
    slotsByHour[slot.hour].items = items;
  });
  return slotsByHour;
}

async function saveActivity(hour, data) {
  const slot = currentSlotsByHour[hour];
  const slotId = data.anchor_slot_id ?? slot?.slot_id;
  if (!slotId) return;

  const res = await fetch(`${CALENDAR_API_BASE}/calendar/slot/${slotId}/item`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      item_id: data.item_id ?? null,
      title: data.title,
      item_kind: data.item_kind || 'note',
      featured: Boolean(data.featured),
      start_minute: data.start_minute,
      duration_minutes: data.duration_minutes
    })
  });

  if (!res.ok) {
    throw new Error(await res.text());
  }
  const result = await res.json();
  notifyCalendarConflicts(result.conflicts);
  return result;
}

function notifyCalendarConflicts(conflicts) {
  if (!conflicts?.length) return;
  const names = conflicts.map(item => item.title || 'Untitled event');
  alert(`This event overlaps with: ${names.join(', ')}. Both events were kept.`);
}

async function swapActivities(fromHour, toHour) {
  const fromSlot = currentSlotsByHour[fromHour];
  const toSlot = currentSlotsByHour[toHour];
  if (!fromSlot?.slot_id || !toSlot?.slot_id) return;

  const res = await fetch(`${CALENDAR_API_BASE}/calendar/swap`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      from_slot_id: fromSlot.slot_id,
      to_slot_id: toSlot.slot_id
    })
  });

  if (!res.ok) {
    throw new Error(await res.text());
  }
  notifyCalendarConflicts((await res.json()).conflicts);
}

async function deleteActivity(hour, item) {
  const slot = currentSlotsByHour[hour];
  const slotId = item.anchor_slot_id ?? slot?.slot_id;
  if (!slotId) return;

  const res = await fetch(`${CALENDAR_API_BASE}/calendar/slot/${slotId}/item`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ item_id: item.id, title: '' })
  });

  if (!res.ok) {
    throw new Error(await res.text());
  }
}

async function addTaskToSlot(hour) {
  const slot = currentSlotsByHour[hour];
  if (!slot) return;

  const title = (prompt('Nueva tarea para este slot') || '').trim();
  if (!title) return;

  try {
    await saveActivity(hour, { item_id: null, title, start_minute: 0, duration_minutes: 60 });
    await renderSchedule();
  } catch (err) {
    console.error('Error adding task to slot:', err);
  }
}

async function adjustTaskDuration(hour, targetItemId) {
  const slot = currentSlotsByHour[hour];
  if (!slot) return;

  const item = (slot.items || []).find(entry => entry.id === targetItemId);
  if (!item) return;
  const input = prompt('Duration in minutes (1-1440)', String(item.duration_minutes ?? 60));
  if (input === null) return;
  const targetMinutes = Number(input);
  if (!Number.isInteger(targetMinutes) || targetMinutes < 1 || targetMinutes > 1440) {
    alert('Duration must be a whole number between 1 and 1440 minutes.');
    return;
  }

  try {
    await saveActivity(hour, { item_id: item.id, title: item.title, item_kind: item.item_kind,
      anchor_slot_id: item.anchor_slot_id, featured: item.featured,
      start_minute: item.anchor_start_minute ?? item.start_minute ?? 0, duration_minutes: targetMinutes });
    await renderSchedule();
  } catch (err) {
    console.error('Error adjusting task duration:', err);
    alert('Could not update the duration.');
  }
}

function makeTaskRow(hour, item, showAdd, overlaps = []) {
  const row = document.createElement('div');
  row.className = 'slot-task-row';

  const title = document.createElement('button');
  title.className = 'slot-task-title';
  title.type = 'button';
  title.textContent = `${overlaps.length ? '⚠ ' : ''}${item.title || 'Task'}`;
  title.title = overlaps.length ? `Overlaps with: ${overlaps.join(', ')}` : 'Renombrar tarea';
  title.addEventListener('click', async () => {
    const next = (prompt('Editar tarea', item.title || '') || '').trim();
    if (!next || next === item.title) return;
    try {
      await saveActivity(hour, {
        item_id: item.id,
        anchor_slot_id: item.anchor_slot_id,
        title: next,
        item_kind: item.item_kind,
        featured: item.featured,
        start_minute: item.anchor_start_minute ?? item.start_minute ?? 0,
        duration_minutes: item.duration_minutes ?? 60
      });
      await renderSchedule();
    } catch (err) {
      console.error('Error renaming task:', err);
    }
  });

  const dur = document.createElement('button');
  dur.className = 'slot-task-duration';
  dur.type = 'button';
  dur.textContent = `${item.duration_minutes ?? 60}m`;
  dur.title = 'Ajustar minutos';
  dur.addEventListener('click', () => adjustTaskDuration(hour, item.id));

  const star = document.createElement('button');
  star.className = 'slot-task-star' + (item.featured ? ' active' : '');
  star.type = 'button';
  star.textContent = '★';
  star.title = item.featured ? 'Quitar destacado' : 'Destacar';
  star.addEventListener('click', async () => {
    try {
      const res = await fetch(`${CALENDAR_API_BASE}/calendar/item/${item.id}/featured`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({})
      });
      if (!res.ok) throw new Error(await res.text());
      await renderSchedule();
    } catch (err) {
      console.error('Error toggling featured:', err);
    }
  });

  const del = document.createElement('button');
  del.className = 'slot-task-delete';
  del.type = 'button';
  del.textContent = '×';
  del.title = 'Eliminar tarea';
  del.addEventListener('click', async () => {
    try {
      await deleteActivity(hour, item);
      await renderSchedule();
    } catch (err) {
      console.error('Error deleting task:', err);
    }
  });

  row.appendChild(title);
  row.appendChild(dur);
  row.appendChild(star);
  row.appendChild(del);

  if (showAdd) {
    const addBtn = document.createElement('button');
    addBtn.className = 'slot-add-btn';
    addBtn.type = 'button';
    addBtn.textContent = '+';
    addBtn.title = 'Añadir otra tarea';
    addBtn.addEventListener('click', () => addTaskToSlot(hour));
    row.appendChild(addBtn);
  }

  return row;
}

async function renderSchedule() {
  if (!scheduleDate || !scheduleHours) return;

  const day = selectedDate;
  const options = { weekday: 'long', month: 'long', day: 'numeric' };
  scheduleDate.textContent = day.toLocaleDateString('en-US', options);

  // Guard against overlapping renders (e.g. fast day clicks) appending slots twice
  const renderSeq = ++scheduleRenderSeq;
  let slotsByHour;
  try {
    slotsByHour = await loadActivities();
  } catch (err) {
    if (renderSeq !== scheduleRenderSeq) return;
    console.error('Error loading calendar activities:', err);
    scheduleHours.innerHTML = '<div class="hour-slot" style="grid-column:1 / -1;">Error loading calendar</div>';
    return;
  }
  if (renderSeq !== scheduleRenderSeq) return;
  currentSlotsByHour = slotsByHour;
  scheduleHours.innerHTML = '';
  const allItems = [...new Map(Object.values(slotsByHour).flatMap(slot => slot.items)
    .map(item => [item.id, item])).values()];
  
  const occupiedHours = Object.values(slotsByHour).filter(slot => slot.items.length).map(slot => slot.hour);
  const firstHour = Math.min(5, ...occupiedHours);
  const lastHour = Math.max(21, ...occupiedHours);
  for (let hour = firstHour; hour <= lastHour; hour++) {
    const hourSlot = document.createElement('div');
    hourSlot.classList.add('hour-slot');
    hourSlot.dataset.hour = hour;
    
    const hourLabel = document.createElement('div');
    hourLabel.classList.add('hour-label');
    hourLabel.textContent = `${hour.toString().padStart(2, '0')}:00`;

    const slot = currentSlotsByHour[hour] || { items: [] };
    const items = (slot.items || []).slice().sort((a, b) => (a.start_minute ?? 0) - (b.start_minute ?? 0));

    const slotContent = document.createElement('div');
    slotContent.className = 'slot-content';

    items.forEach((item, idx) => {
      const isLast = idx === items.length - 1;
      const showAdd = isLast;
      const start = Date.parse(item.start_time);
      const end = Date.parse(item.end_time);
      const overlaps = allItems.filter(other => other.id !== item.id &&
        start < Date.parse(other.end_time) && end > Date.parse(other.start_time))
        .map(other => other.title || 'Untitled event');
      slotContent.appendChild(makeTaskRow(hour, item, showAdd, overlaps));
    });

    if (items.length === 0) {
      const emptyRow = document.createElement('div');
      emptyRow.className = 'slot-empty-row';

      const quickInput = document.createElement('input');
      quickInput.type = 'text';
      quickInput.className = 'activity-input';
      quickInput.placeholder = 'Activity';
      quickInput.dataset.hour = String(hour);

      quickInput.addEventListener('keydown', async (e) => {
        if (e.key !== 'Enter') return;
        e.preventDefault();
        const title = quickInput.value.trim();
        if (!title) return;
        try {
          await saveActivity(hour, {
            item_id: null,
            title,
            start_minute: 0,
            duration_minutes: 60
          });
          await renderSchedule();
        } catch (err) {
          console.error('Error creating slot activity:', err);
        }
      });

      const addBtn = document.createElement('button');
      addBtn.className = 'slot-add-btn';
      addBtn.type = 'button';
      addBtn.textContent = '+';
      addBtn.title = 'A\u00f1adir tarea';
      addBtn.addEventListener('click', () => addTaskToSlot(hour));

      emptyRow.appendChild(quickInput);
      emptyRow.appendChild(addBtn);
      slotContent.appendChild(emptyRow);
    }

    const canDrag = items.length === 1 && (items[0].anchor_slot_id ?? slot.slot_id) === slot.slot_id;
    hourSlot.draggable = canDrag;
    if (canDrag) {
      hourSlot.classList.add('slot-draggable');
      hourSlot.addEventListener('dragstart', () => {
        draggedHour = hour;
        hourSlot.classList.add('dragging');
      });
      hourSlot.addEventListener('dragend', () => {
        draggedHour = null;
        hourSlot.classList.remove('dragging');
      });
    }
    
    // Drop zone events
    hourSlot.addEventListener('dragover', (e) => {
      e.preventDefault();
      hourSlot.classList.add('drag-over');
    });
    
    hourSlot.addEventListener('dragleave', (e) => {
      hourSlot.classList.remove('drag-over');
    });
    
    hourSlot.addEventListener('drop', (e) => {
      e.preventDefault();
      hourSlot.classList.remove('drag-over');
      
      const targetHour = parseInt(hourSlot.dataset.hour);
      
      if (draggedHour !== null && draggedHour !== targetHour) {
        if (items.length > 1 || items.some(item => item.anchor_slot_id != null && item.anchor_slot_id !== slot.slot_id)) {
          alert('Dragging to an hour with multiple or continuing events is not supported.');
          return;
        }
        swapActivities(draggedHour, targetHour)
          .then(() => renderSchedule())
          .catch(err => console.error('Error swapping calendar activities:', err));
      }
    });
    
    // Highlight current hour only when viewing today
    const now = new Date();
    const isToday = toIsoDate(day) === toIsoDate(now);
    const currentHour = now.getHours();
    if (isToday && hour === currentHour) {
      hourSlot.classList.add('current-hour');
    }

    hourSlot.appendChild(hourLabel);
    hourSlot.appendChild(slotContent);
    scheduleHours.appendChild(hourSlot);
  }
  
  // Scroll to current hour
  setTimeout(() => {
    const currentSlot = scheduleHours.querySelector('.current-hour');
    if (currentSlot) {
      currentSlot.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
  }, 100);
}

if (monthCalendarPrev) {
  monthCalendarPrev.addEventListener('click', () => {
    monthCursor = new Date(monthCursor.getFullYear(), monthCursor.getMonth() - 1, 1);
    refreshMonthCalendar();
  });
}

if (monthCalendarNext) {
  monthCalendarNext.addEventListener('click', () => {
    monthCursor = new Date(monthCursor.getFullYear(), monthCursor.getMonth() + 1, 1);
    refreshMonthCalendar();
  });
}

if (scheduleCreateEventBtn) {
  scheduleCreateEventBtn.addEventListener('click', async () => {
    const title = (prompt('Event title') || '').trim();
    if (!title) return;

    const durationInput = prompt('Duration in minutes', '60');
    if (!durationInput) return;
    const duration = Number(durationInput);
    if (!Number.isFinite(duration) || duration <= 0) {
      alert('Duration must be a positive number');
      return;
    }

    // Suggest a free slot that respects task pressure per franja.
    let suggestedStart = '09:00';
    try {
      const day = getSelectedDayIso();
      const availRes = await fetch(
        `${CALENDAR_API_BASE}/calendar/availability?day=${encodeURIComponent(day)}&duration=${duration}`
      );
      if (availRes.ok) {
        const avail = await availRes.json();
        if (avail.suggested_slot) {
          suggestedStart = avail.suggested_slot.start;
        }
        const lines = (avail.free_slots || []).map(s => {
          const flag = s.franja_saturated ? ' ⚠ franja saturada de tareas' : '';
          return `• ${s.start}–${s.end} (${s.length_minutes} min)${flag}`;
        });
        if (lines.length) {
          alert('Huecos libres para ' + duration + ' min:\n\n' + lines.join('\n'));
        } else {
          alert('No hay ningún hueco libre de ' + duration + ' min ese día.');
        }
      }
    } catch (err) {
      console.error('Error loading availability:', err);
    }

    const timeInput = prompt('Start time (HH:MM)', suggestedStart);
    if (!timeInput) return;
    const hm = parseHourMinute(timeInput);
    if (!hm) {
      alert('Invalid time. Use HH:MM');
      return;
    }

    const startDt = new Date(
      selectedDate.getFullYear(),
      selectedDate.getMonth(),
      selectedDate.getDate(),
      hm.hour,
      hm.minute,
      0,
      0
    );
    const endDt = new Date(startDt.getTime() + duration * 60 * 1000);

    const anchorSlot = currentSlotsByHour[hm.hour];
    if (!anchorSlot?.slot_id) {
      alert('No slot available for that hour');
      return;
    }

    try {
      const res = await fetch(`${CALENDAR_API_BASE}/calendar/slot/${anchorSlot.slot_id}/item`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          title,
          item_kind: 'event',
          duration_minutes: duration,
          start_minute: hm.minute,
          start_time: toLocalIsoDateTime(startDt),
          end_time: toLocalIsoDateTime(endDt)
        })
      });

      if (!res.ok) {
        const errText = await res.text();
        throw new Error(errText);
      }

      notifyCalendarConflicts((await res.json()).conflicts);
      await refreshMonthCalendar();
      await renderSchedule();
    } catch (err) {
      console.error('Error creating event:', err);
      alert('Could not create event.');
    }
  });
}

// Initial render
refreshMonthCalendar().then(() => renderSchedule());
document.getElementById('tab2')?.addEventListener('change', (event) => {
  if (event.target.checked) refreshMonthCalendar().then(() => renderSchedule());
});
