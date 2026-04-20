import { useEffect, useMemo, useState } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  Eye,
  Filter,
  Image,
  Leaf,
  Loader2,
  PenLine,
  RefreshCw,
  Sparkles,
  Trash2,
  Upload,
  Video,
} from 'lucide-react';
import Card, { CardHeader, CardTitle, CardContent } from '@/components/ui/Card';
import Badge from '@/components/ui/Badge';
import Button from '@/components/ui/Button';
import Input, { Select } from '@/components/ui/Input';
import { useAuthStore } from '@/stores/authStore';
import { visionAPI } from '@/lib/api/endpoints';

const defaultUploadForm = {
  file: null,
  subject_type: 'plant',
  capture_reason: 'plant_trigger',
  media_type: 'image',
  mission_type: 'farm_surveillance',
  category: '',
  vehicle_id: '',
  mission_id: '',
  tags: '',
  labels: '',
  notes: '',
  metadata_json: '{}',
};

const defaultReviewForm = {
  category: '',
  review_status: 'unreviewed',
  tags: '',
  notes: '',
  metadata_json: '{}',
};

const subjectOptions = [
  { value: '', label: 'All subjects' },
  { value: 'plant', label: 'Plant' },
  { value: 'animal', label: 'Animal' },
  { value: 'person', label: 'Person' },
  { value: 'fire', label: 'Fire/Smoke' },
  { value: 'landing', label: 'Landing' },
  { value: 'unknown', label: 'Unknown' },
];

const analysisOptions = [
  { value: '', label: 'All analysis states' },
  { value: 'pending', label: 'Pending' },
  { value: 'processing', label: 'Processing' },
  { value: 'completed', label: 'Completed' },
  { value: 'failed', label: 'Failed' },
  { value: 'review_required', label: 'Review required' },
];

const reviewOptions = [
  { value: '', label: 'All review states' },
  { value: 'unreviewed', label: 'Unreviewed' },
  { value: 'approved', label: 'Approved' },
  { value: 'needs_correction', label: 'Needs correction' },
  { value: 'deleted', label: 'Deleted' },
];

function humanize(value) {
  return String(value || '')
    .replace(/[_-]+/g, ' ')
    .replace(/\b\w/g, (letter) => letter.toUpperCase())
    .trim();
}

function formatBytes(bytes) {
  const size = Number(bytes) || 0;
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${(size / (1024 * 1024)).toFixed(1)} MB`;
}

function formatDateTime(value) {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return '—';
  return date.toLocaleString();
}

function splitList(value) {
  return String(value || '')
    .split(',')
    .map((part) => part.trim())
    .filter(Boolean);
}

function parseJsonOrNull(value) {
  const raw = String(value || '').trim();
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === 'object' ? parsed : null;
  } catch {
    return null;
  }
}

function safeStringify(value) {
  if (!value) return '{}';
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return '{}';
  }
}

function subjectColor(subject) {
  switch (subject) {
    case 'plant':
      return 'green';
    case 'animal':
      return 'amber';
    case 'person':
      return 'red';
    case 'fire':
      return 'red';
    case 'landing':
      return 'cyan';
    default:
      return 'gray';
  }
}

function analysisColor(status) {
  switch (status) {
    case 'completed':
      return 'green';
    case 'processing':
      return 'cyan';
    case 'review_required':
      return 'amber';
    case 'failed':
      return 'red';
    default:
      return 'gray';
  }
}

function reviewColor(status) {
  switch (status) {
    case 'approved':
      return 'green';
    case 'needs_correction':
      return 'amber';
    case 'deleted':
      return 'red';
    default:
      return 'gray';
  }
}

function mediaIcon(mediaType) {
  return mediaType === 'video' ? Video : Image;
}

export default function PlantsPage() {
  const user = useAuthStore((state) => state.user);
  const orgId = user?.organization_id || null;

  const [items, setItems] = useState([]);
  const [selectedId, setSelectedId] = useState(null);
  const [loading, setLoading] = useState(false);
  const [loadingPreview, setLoadingPreview] = useState(false);
  const [error, setError] = useState('');
  const [uploading, setUploading] = useState(false);
  const [savingReview, setSavingReview] = useState(false);
  const [runningAnalysis, setRunningAnalysis] = useState(false);
  const [filters, setFilters] = useState({
    query: '',
    subject_type: '',
    analysis_status: '',
    review_status: '',
    category: '',
  });
  const [uploadForm, setUploadForm] = useState(defaultUploadForm);
  const [reviewForm, setReviewForm] = useState(defaultReviewForm);
  const [previewUrl, setPreviewUrl] = useState('');
  const [previewError, setPreviewError] = useState('');
  const [refreshIndex, setRefreshIndex] = useState(0);

  const selectedItem = useMemo(() => items.find((item) => item.id === selectedId) || null, [items, selectedId]);

  const summary = useMemo(() => {
    const total = items.length;
    const plants = items.filter((item) => item.subject_type === 'plant').length;
    const pending = items.filter((item) => item.analysis_status === 'pending' || item.analysis_status === 'processing').length;
    const flagged = items.filter((item) => item.review_status === 'needs_correction' || item.analysis_status === 'review_required').length;
    return { total, plants, pending, flagged };
  }, [items]);

  const filteredItems = useMemo(() => {
    const query = filters.query.trim().toLowerCase();
    return items.filter((item) => {
      const matchesQuery =
        !query ||
        [item.original_filename, item.category, item.notes, item.mission_type, ...(item.tags || []), ...(item.labels || [])]
          .filter(Boolean)
          .some((value) => String(value).toLowerCase().includes(query));
      const matchesSubject = !filters.subject_type || item.subject_type === filters.subject_type;
      const matchesAnalysis = !filters.analysis_status || item.analysis_status === filters.analysis_status;
      const matchesReview = !filters.review_status || item.review_status === filters.review_status;
      const matchesCategory = !filters.category || String(item.category || '').toLowerCase().includes(filters.category.trim().toLowerCase());
      return matchesQuery && matchesSubject && matchesAnalysis && matchesReview && matchesCategory;
    });
  }, [items, filters]);

  const groupedFilteredItems = useMemo(() => {
    const groups = new Map();
    filteredItems.forEach((item) => {
      const key = String(item.category || item.subject_type || 'uncategorized').trim() || 'uncategorized';
      const list = groups.get(key) || [];
      list.push(item);
      groups.set(key, list);
    });

    return Array.from(groups.entries());
  }, [filteredItems]);

  useEffect(() => {
    if (!items.length) {
      setSelectedId(null);
      return;
    }
    if (!selectedId || !items.some((item) => item.id === selectedId)) {
      setSelectedId(items[0].id);
    }
  }, [items, selectedId]);

  useEffect(() => {
    if (!selectedItem) {
      setPreviewUrl('');
      setPreviewError('');
      setLoadingPreview(false);
      setReviewForm(defaultReviewForm);
      return undefined;
    }

    setReviewForm({
      category: selectedItem.category || '',
      review_status: selectedItem.review_status || 'unreviewed',
      tags: Array.isArray(selectedItem.tags) ? selectedItem.tags.join(', ') : '',
      notes: selectedItem.notes || '',
      metadata_json: safeStringify(selectedItem.metadata),
    });

    let active = true;
    let objectUrl = '';

    const loadPreview = async () => {
      setLoadingPreview(true);
      setPreviewError('');
      try {
        const { data } = await visionAPI.fetchFile(selectedItem.id);
        if (!active) return;
        objectUrl = URL.createObjectURL(data);
        setPreviewUrl(objectUrl);
      } catch (err) {
        if (!active) return;
        setPreviewUrl('');
        setPreviewError(err.response?.data?.detail || 'Unable to load media preview');
      } finally {
        if (active) setLoadingPreview(false);
      }
    };

    loadPreview();

    return () => {
      active = false;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [selectedItem]);

  useEffect(() => {
    if (!orgId) return;

    let active = true;

    const loadItems = async () => {
      setLoading(true);
      setError('');
      try {
        const { data } = await visionAPI.list({ limit: 200 });
        if (!active) return;
        setItems(data.items || []);
      } catch (err) {
        if (!active) return;
        setError(err.response?.data?.detail || 'Failed to load plant media');
      } finally {
        if (active) setLoading(false);
      }
    };

    loadItems();
    return () => {
      active = false;
    };
  }, [orgId, refreshIndex]);

  const handleUpload = async (event) => {
    event.preventDefault();
    if (!uploadForm.file) {
      setError('Choose a file before uploading.');
      return;
    }

    const metadata = parseJsonOrNull(uploadForm.metadata_json);
    if (uploadForm.metadata_json.trim() && !metadata) {
      setError('Upload metadata must be valid JSON.');
      return;
    }

    setUploading(true);
    setError('');
    try {
      const formData = new FormData();
      formData.append('file', uploadForm.file);
      formData.append('subject_type', uploadForm.subject_type);
      formData.append('capture_reason', uploadForm.capture_reason);
      formData.append('media_type', uploadForm.media_type);
      formData.append('mission_type', uploadForm.mission_type);
      if (uploadForm.vehicle_id.trim()) formData.append('vehicle_id', uploadForm.vehicle_id.trim());
      if (uploadForm.mission_id.trim()) formData.append('mission_id', uploadForm.mission_id.trim());
      if (uploadForm.category.trim()) formData.append('category', uploadForm.category.trim());
      if (uploadForm.labels.trim()) formData.append('labels', uploadForm.labels.trim());
      if (uploadForm.tags.trim()) formData.append('tags', uploadForm.tags.trim());
      if (uploadForm.notes.trim()) formData.append('notes', uploadForm.notes.trim());
      if (uploadForm.metadata_json.trim()) formData.append('metadata_json', uploadForm.metadata_json.trim());

      const { data } = await visionAPI.upload(formData);
      setUploadForm(defaultUploadForm);
      setSelectedId(data.id);
      setRefreshIndex((value) => value + 1);
    } catch (err) {
      setError(err.response?.data?.detail || 'Failed to upload media');
    } finally {
      setUploading(false);
    }
  };

  const handleAnalyze = async (mediaId = selectedItem?.id) => {
    if (!mediaId) return;
    setRunningAnalysis(true);
    setError('');
    try {
      await visionAPI.analyze({ media_ids: [mediaId], force: true });
      setRefreshIndex((value) => value + 1);
    } catch (err) {
      setError(err.response?.data?.detail || 'Analysis failed');
    } finally {
      setRunningAnalysis(false);
    }
  };

  const handleSaveReview = async () => {
    if (!selectedItem) return;

    const metadata = parseJsonOrNull(reviewForm.metadata_json);
    if (reviewForm.metadata_json.trim() && !metadata) {
      setError('Review metadata must be valid JSON.');
      return;
    }

    setSavingReview(true);
    setError('');
    try {
      await visionAPI.update(selectedItem.id, {
        category: reviewForm.category.trim() || null,
        review_status: reviewForm.review_status,
        tags: splitList(reviewForm.tags),
        notes: reviewForm.notes.trim() || null,
        metadata,
      });
      setRefreshIndex((value) => value + 1);
    } catch (err) {
      setError(err.response?.data?.detail || 'Failed to save review');
    } finally {
      setSavingReview(false);
    }
  };

  const handleDelete = async () => {
    if (!selectedItem) return;
    const confirmed = window.confirm(`Delete ${selectedItem.original_filename}?`);
    if (!confirmed) return;

    setError('');
    try {
      await visionAPI.delete(selectedItem.id);
      setRefreshIndex((value) => value + 1);
    } catch (err) {
      setError(err.response?.data?.detail || 'Failed to delete media');
    }
  };

  const selectedDetections = Array.isArray(selectedItem?.detections) ? selectedItem.detections : [];
  const selectedPlantResult = selectedItem?.plant_result || null;
  const PreviewIcon = mediaIcon(selectedItem?.media_type);

  return (
    <div className="space-y-6">
      <section className="relative overflow-hidden rounded-3xl border border-slate-700/60 bg-gradient-to-br from-slate-950 via-slate-900 to-emerald-950/60 p-6 md:p-8">
        <div className="absolute inset-0 bg-[radial-gradient(circle_at_top_right,rgba(52,211,153,0.18),transparent_35%),radial-gradient(circle_at_bottom_left,rgba(59,130,246,0.18),transparent_30%)]" />
        <div className="relative flex flex-col gap-5 xl:flex-row xl:items-end xl:justify-between">
          <div className="max-w-3xl space-y-4">
            <div className="inline-flex items-center gap-2 rounded-full border border-emerald-500/30 bg-emerald-500/10 px-3 py-1 text-xs font-semibold uppercase tracking-[0.2em] text-emerald-300">
              <Leaf className="h-3.5 w-3.5" />
              Plants review
            </div>
            <div>
              <h1 className="text-3xl md:text-4xl font-bold text-slate-50 tracking-tight">Server-side vision for crops, animals, and restricted zones</h1>
              <p className="mt-3 max-w-2xl text-sm md:text-base text-slate-300">
                Upload drone captures, run backend analysis, review detections, and correct labels before the data reaches the mission and alert workflows.
              </p>
            </div>
            <div className="flex flex-wrap gap-2">
              <Badge color="green" dot>{`${summary.total} media items`}</Badge>
              <Badge color="cyan" dot>{`${summary.pending} pending analysis`}</Badge>
              <Badge color="amber" dot>{`${summary.flagged} flagged for review`}</Badge>
              <Badge color="gray" dot>{`${summary.plants} plant captures`}</Badge>
            </div>
          </div>
          <div className="flex flex-wrap gap-3">
            <Button variant="secondary" icon={RefreshCw} onClick={() => setRefreshIndex((value) => value + 1)} disabled={loading}>
              Refresh
            </Button>
            <Button variant="outline" icon={Sparkles} onClick={() => handleAnalyze(selectedItem?.id)} disabled={!selectedItem || runningAnalysis}>
              Analyze selected
            </Button>
          </div>
        </div>
      </section>

      {!orgId ? (
        <Card>
          <div className="flex items-start gap-3">
            <AlertTriangle className="mt-0.5 h-5 w-5 text-amber-400" />
            <div>
              <p className="font-semibold text-slate-100">Organization context unavailable</p>
              <p className="text-sm text-slate-400 mt-1">Load a signed-in user with an organization before browsing vision media.</p>
            </div>
          </div>
        </Card>
      ) : (
        <div className="grid gap-6 xl:grid-cols-[1.05fr_0.95fr]">
          <div className="space-y-6">
            <Card>
              <CardHeader>
                <CardTitle subtitle="Upload a capture for backend analysis">Upload Media</CardTitle>
              </CardHeader>
              <CardContent>
                <form className="grid gap-4 md:grid-cols-2" onSubmit={handleUpload}>
                  <div className="md:col-span-2">
                    <Input
                      type="file"
                      label="Capture File"
                      accept="image/*,video/*"
                      onChange={(event) => setUploadForm((state) => ({ ...state, file: event.target.files?.[0] || null }))}
                    />
                    {uploadForm.file && <p className="mt-1 text-xs text-slate-500">Selected: {uploadForm.file.name}</p>}
                  </div>
                  <Select
                    label="Subject Type"
                    value={uploadForm.subject_type}
                    onChange={(event) => setUploadForm((state) => ({ ...state, subject_type: event.target.value }))}
                    options={subjectOptions.filter((option) => option.value)}
                  />
                  <Select
                    label="Capture Reason"
                    value={uploadForm.capture_reason}
                    onChange={(event) => setUploadForm((state) => ({ ...state, capture_reason: event.target.value }))}
                    options={[
                      { value: 'plant_trigger', label: 'Plant trigger' },
                      { value: 'animal_geofence', label: 'Animal geofence' },
                      { value: 'person_restricted_zone', label: 'Person restricted zone' },
                      { value: 'fire_alert', label: 'Fire alert' },
                      { value: 'mission_scan', label: 'Mission scan' },
                      { value: 'manual', label: 'Manual' },
                      { value: 'landing', label: 'Landing' },
                      { value: 'unknown', label: 'Unknown' },
                    ]}
                  />
                  <Select
                    label="Media Type"
                    value={uploadForm.media_type}
                    onChange={(event) => setUploadForm((state) => ({ ...state, media_type: event.target.value }))}
                    options={[
                      { value: 'image', label: 'Image' },
                      { value: 'video', label: 'Video' },
                    ]}
                  />
                  <Input
                    label="Mission Type"
                    value={uploadForm.mission_type}
                    onChange={(event) => setUploadForm((state) => ({ ...state, mission_type: event.target.value }))}
                    placeholder="farm_surveillance"
                  />
                  <Input
                    label="Category"
                    value={uploadForm.category}
                    onChange={(event) => setUploadForm((state) => ({ ...state, category: event.target.value }))}
                    placeholder="plant, cow, intrusion, ..."
                  />
                  <Input
                    label="Vehicle ID"
                    value={uploadForm.vehicle_id}
                    onChange={(event) => setUploadForm((state) => ({ ...state, vehicle_id: event.target.value }))}
                    placeholder="Optional"
                  />
                  <Input
                    label="Mission ID"
                    value={uploadForm.mission_id}
                    onChange={(event) => setUploadForm((state) => ({ ...state, mission_id: event.target.value }))}
                    placeholder="Optional"
                  />
                  <div className="md:col-span-2">
                    <Input
                      label="Labels"
                      value={uploadForm.labels}
                      onChange={(event) => setUploadForm((state) => ({ ...state, labels: event.target.value }))}
                      placeholder="comma,separated,labels"
                    />
                  </div>
                  <div className="md:col-span-2">
                    <Input
                      label="Tags"
                      value={uploadForm.tags}
                      onChange={(event) => setUploadForm((state) => ({ ...state, tags: event.target.value }))}
                      placeholder="comma,separated,tags"
                    />
                  </div>
                  <div className="md:col-span-2">
                    <label className="block text-sm font-medium text-slate-300 mb-1.5">Notes</label>
                    <textarea
                      value={uploadForm.notes}
                      onChange={(event) => setUploadForm((state) => ({ ...state, notes: event.target.value }))}
                      className="w-full min-h-[96px] rounded-lg border border-slate-700 bg-slate-800 px-4 py-2.5 text-sm text-slate-100 placeholder:text-slate-500 focus:outline-none focus:ring-2 focus:ring-blue-500/50 focus:border-blue-500"
                      placeholder="Optional operator note"
                    />
                  </div>
                  <div className="md:col-span-2">
                    <label className="block text-sm font-medium text-slate-300 mb-1.5">Metadata JSON</label>
                    <textarea
                      value={uploadForm.metadata_json}
                      onChange={(event) => setUploadForm((state) => ({ ...state, metadata_json: event.target.value }))}
                      className="w-full min-h-[96px] rounded-lg border border-slate-700 bg-slate-800 px-4 py-2.5 text-sm text-slate-100 font-mono placeholder:text-slate-500 focus:outline-none focus:ring-2 focus:ring-blue-500/50 focus:border-blue-500"
                      placeholder='{"zone_state":"outside"}'
                    />
                  </div>
                  <div className="md:col-span-2 flex items-center justify-end">
                    <Button type="submit" icon={Upload} loading={uploading}>
                      Upload and store
                    </Button>
                  </div>
                </form>
              </CardContent>
            </Card>

            <Card>
              <CardHeader
                className="items-start gap-4"
                action={
                  <Button variant="ghost" size="sm" icon={Filter} onClick={() => setFilters({ query: '', subject_type: '', analysis_status: '', review_status: '', category: '' })}>
                    Clear filters
                  </Button>
                }
              >
                <CardTitle subtitle="Filter backend captures before review">Library</CardTitle>
              </CardHeader>
              <CardContent>
                <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-4">
                  <Input
                    value={filters.query}
                    onChange={(event) => setFilters((state) => ({ ...state, query: event.target.value }))}
                    placeholder="Search filename, tag, note"
                  />
                  <Select
                    value={filters.subject_type}
                    onChange={(event) => setFilters((state) => ({ ...state, subject_type: event.target.value }))}
                    options={subjectOptions}
                  />
                  <Select
                    value={filters.analysis_status}
                    onChange={(event) => setFilters((state) => ({ ...state, analysis_status: event.target.value }))}
                    options={analysisOptions}
                  />
                  <Select
                    value={filters.review_status}
                    onChange={(event) => setFilters((state) => ({ ...state, review_status: event.target.value }))}
                    options={reviewOptions}
                  />
                </div>
                <div className="mt-3">
                  <Input
                    value={filters.category}
                    onChange={(event) => setFilters((state) => ({ ...state, category: event.target.value }))}
                    placeholder="Filter by category"
                  />
                </div>
              </CardContent>
            </Card>

            <Card>
              <CardHeader
                action={<span className="text-xs text-slate-500">{filteredItems.length} item(s)</span>}
              >
                <CardTitle subtitle="Browse captures from the server-side analysis pipeline">Media Library</CardTitle>
              </CardHeader>
              <CardContent>
                {error && (
                  <div className="mb-4 rounded-xl border border-red-500/30 bg-red-500/10 px-4 py-3 text-sm text-red-300">
                    {error}
                  </div>
                )}

                {loading ? (
                  <div className="flex items-center gap-3 py-10 text-slate-400">
                    <Loader2 className="h-5 w-5 animate-spin" />
                    Loading vision media...
                  </div>
                ) : filteredItems.length === 0 ? (
                  <div className="rounded-2xl border border-dashed border-slate-700 bg-slate-900/40 p-8 text-center">
                    <Leaf className="mx-auto h-10 w-10 text-emerald-400/70" />
                    <p className="mt-3 font-semibold text-slate-100">No media matches the current filters</p>
                    <p className="mt-1 text-sm text-slate-500">Upload a capture or clear the filters to see the full library.</p>
                  </div>
                ) : (
                  <div className="space-y-5 max-h-[780px] overflow-y-auto pr-1">
                    {groupedFilteredItems.map(([groupKey, groupItems]) => (
                      <div key={groupKey} className="space-y-3">
                        <div className="px-2 text-xs font-semibold uppercase tracking-wide text-slate-500">
                          {humanize(groupKey)}
                        </div>
                        {groupItems.map((item) => {
                          const isSelected = item.id === selectedId;
                          const PreviewThumb = mediaIcon(item.media_type);
                          return (
                            <button
                              key={item.id}
                              onClick={() => setSelectedId(item.id)}
                              className={`w-full rounded-2xl border p-4 text-left transition-all duration-200 ${
                                isSelected
                                  ? 'border-blue-500/40 bg-blue-500/10 shadow-lg shadow-blue-500/10'
                                  : 'border-slate-700/70 bg-slate-900/60 hover:border-slate-600 hover:bg-slate-900'
                              }`}
                            >
                              <div className="flex items-start gap-4">
                                <div className="flex h-14 w-14 shrink-0 items-center justify-center rounded-xl border border-slate-700 bg-slate-950/70 text-slate-400">
                                  <PreviewThumb className="h-6 w-6" />
                                </div>
                                <div className="min-w-0 flex-1">
                                  <div className="flex items-start justify-between gap-3">
                                    <div className="min-w-0">
                                      <p className="truncate font-semibold text-slate-100">
                                        {item.category || item.original_filename}
                                      </p>
                                      <p className="truncate text-xs text-slate-500">{item.original_filename}</p>
                                    </div>
                                    <Badge color={analysisColor(item.analysis_status)}>{humanize(item.analysis_status)}</Badge>
                                  </div>
                                  <div className="mt-3 flex flex-wrap gap-2">
                                    <Badge color={subjectColor(item.subject_type)}>{humanize(item.subject_type)}</Badge>
                                    <Badge color={reviewColor(item.review_status)}>{humanize(item.review_status)}</Badge>
                                    <Badge color="gray">{formatBytes(item.size_bytes)}</Badge>
                                  </div>
                                  <div className="mt-3 text-xs text-slate-500 flex flex-wrap gap-x-3 gap-y-1">
                                    <span>{formatDateTime(item.created_at)}</span>
                                    <span>{humanize(item.capture_reason)}</span>
                                    {item.mission_type && <span>{item.mission_type}</span>}
                                  </div>
                                </div>
                              </div>
                            </button>
                          );
                        })}
                      </div>
                    ))}
                  </div>
                )}
              </CardContent>
            </Card>
          </div>

          <Card className="h-fit sticky top-6">
            <CardHeader
              action={selectedItem ? <Badge color={subjectColor(selectedItem.subject_type)}>{humanize(selectedItem.subject_type)}</Badge> : null}
            >
              <CardTitle subtitle={selectedItem ? selectedItem.original_filename : 'Pick an item to inspect'}>
                Review Panel
              </CardTitle>
            </CardHeader>
            <CardContent>
              {!selectedItem ? (
                <div className="rounded-2xl border border-dashed border-slate-700 bg-slate-900/40 p-8 text-center text-sm text-slate-500">
                  <Eye className="mx-auto h-10 w-10 text-slate-500" />
                  <p className="mt-3">Select a capture from the library to inspect detections, analysis output, and review notes.</p>
                </div>
              ) : (
                <div className="space-y-5">
                  <div className="overflow-hidden rounded-2xl border border-slate-700 bg-slate-950/70">
                    <div className="flex items-center justify-between border-b border-slate-800 px-4 py-3 text-xs text-slate-500">
                      <span>{selectedItem.media_type === 'video' ? 'Video preview' : 'Image preview'}</span>
                      <span>{formatBytes(selectedItem.size_bytes)}</span>
                    </div>
                    <div className="flex min-h-[320px] items-center justify-center bg-slate-950/90">
                      {loadingPreview ? (
                        <div className="flex items-center gap-3 text-slate-400">
                          <Loader2 className="h-5 w-5 animate-spin" />
                          Loading preview...
                        </div>
                      ) : previewError ? (
                        <div className="max-w-sm p-6 text-center text-sm text-slate-400">
                          <AlertTriangle className="mx-auto h-10 w-10 text-amber-400" />
                          <p className="mt-3">{previewError}</p>
                        </div>
                      ) : previewUrl && selectedItem.media_type === 'video' ? (
                        <video src={previewUrl} className="h-full w-full object-contain" controls playsInline />
                      ) : previewUrl ? (
                        <img src={previewUrl} alt={selectedItem.original_filename} className="h-full w-full object-contain" />
                      ) : (
                        <div className="p-6 text-center text-sm text-slate-500">
                          <PreviewIcon className="mx-auto h-10 w-10 text-slate-500" />
                          <p className="mt-3">Preview unavailable</p>
                        </div>
                      )}
                    </div>
                  </div>

                  <div className="flex flex-wrap gap-2">
                    <Badge color={analysisColor(selectedItem.analysis_status)}>{humanize(selectedItem.analysis_status)}</Badge>
                    <Badge color={reviewColor(selectedItem.review_status)}>{humanize(selectedItem.review_status)}</Badge>
                    {selectedItem.category && <Badge color="cyan">{selectedItem.category}</Badge>}
                  </div>

                  <div className="grid gap-3 md:grid-cols-2 text-sm">
                    <div className="rounded-xl border border-slate-700 bg-slate-900/60 p-3">
                      <div className="text-xs uppercase tracking-wide text-slate-500">Capture Reason</div>
                      <div className="mt-1 text-slate-100">{humanize(selectedItem.capture_reason)}</div>
                    </div>
                    <div className="rounded-xl border border-slate-700 bg-slate-900/60 p-3">
                      <div className="text-xs uppercase tracking-wide text-slate-500">Mission Type</div>
                      <div className="mt-1 text-slate-100">{selectedItem.mission_type || '—'}</div>
                    </div>
                    <div className="rounded-xl border border-slate-700 bg-slate-900/60 p-3">
                      <div className="text-xs uppercase tracking-wide text-slate-500">Uploaded</div>
                      <div className="mt-1 text-slate-100">{formatDateTime(selectedItem.created_at)}</div>
                    </div>
                    <div className="rounded-xl border border-slate-700 bg-slate-900/60 p-3">
                      <div className="text-xs uppercase tracking-wide text-slate-500">Reviewed</div>
                      <div className="mt-1 text-slate-100">{formatDateTime(selectedItem.reviewed_at)}</div>
                    </div>
                  </div>

                  {selectedDetections.length > 0 && (
                    <div className="rounded-2xl border border-slate-700 bg-slate-900/50 p-4">
                      <div className="flex items-center gap-2 text-sm font-semibold text-slate-100">
                        <Sparkles className="h-4 w-4 text-cyan-400" />
                        Detections
                      </div>
                      <div className="mt-3 space-y-2 max-h-52 overflow-y-auto pr-1">
                        {selectedDetections.map((detection, index) => (
                          <div key={`${detection.label}-${index}`} className="rounded-xl border border-slate-700 bg-slate-950/70 p-3 text-sm">
                            <div className="flex items-center justify-between gap-3">
                              <span className="font-medium text-slate-100">{detection.label}</span>
                              <span className="text-xs text-slate-400">{Math.round((detection.confidence || 0) * 100)}%</span>
                            </div>
                            {detection.bbox && (
                              <div className="mt-2 text-xs text-slate-500">
                                Box: {Math.round(detection.bbox.x)}, {Math.round(detection.bbox.y)}, {Math.round(detection.bbox.width)} x {Math.round(detection.bbox.height)}
                              </div>
                            )}
                          </div>
                        ))}
                      </div>
                    </div>
                  )}

                  {selectedPlantResult && (
                    <div className={`rounded-2xl border p-4 ${selectedPlantResult.health_status === 'unhealthy' ? 'border-red-500/30 bg-red-500/10' : 'border-emerald-500/30 bg-emerald-500/10'}`}>
                      <div className="flex items-center gap-2 text-sm font-semibold text-slate-100">
                        <Leaf className="h-4 w-4 text-emerald-400" />
                        Plant assessment
                      </div>
                      <div className="mt-2 text-sm text-slate-200">
                        Status: <span className="font-medium">{humanize(selectedPlantResult.health_status)}</span>
                        {selectedPlantResult.disease ? <span className="ml-2 text-red-300">{selectedPlantResult.disease}</span> : null}
                      </div>
                      {selectedPlantResult.suggestions?.length > 0 && (
                        <ul className="mt-3 space-y-1 text-sm text-slate-300">
                          {selectedPlantResult.suggestions.map((item) => (
                            <li key={item} className="flex gap-2">
                              <span className="mt-1 h-1.5 w-1.5 rounded-full bg-slate-300" />
                              <span>{item}</span>
                            </li>
                          ))}
                        </ul>
                      )}
                    </div>
                  )}

                  <div className="rounded-2xl border border-slate-700 bg-slate-900/60 p-4 space-y-4">
                    <div className="flex items-center gap-2 text-sm font-semibold text-slate-100">
                      <PenLine className="h-4 w-4 text-blue-400" />
                      Review edits
                    </div>
                    <div className="grid gap-3 md:grid-cols-2">
                      <Input
                        label="Category"
                        value={reviewForm.category}
                        onChange={(event) => setReviewForm((state) => ({ ...state, category: event.target.value }))}
                        placeholder="plant, crop, cow, intrusion..."
                      />
                      <Select
                        label="Review Status"
                        value={reviewForm.review_status}
                        onChange={(event) => setReviewForm((state) => ({ ...state, review_status: event.target.value }))}
                        options={[
                          { value: 'unreviewed', label: 'Unreviewed' },
                          { value: 'approved', label: 'Approved' },
                          { value: 'needs_correction', label: 'Needs correction' },
                        ]}
                      />
                    </div>
                    <Input
                      label="Tags"
                      value={reviewForm.tags}
                      onChange={(event) => setReviewForm((state) => ({ ...state, tags: event.target.value }))}
                      placeholder="comma,separated,tags"
                    />
                    <div>
                      <label className="block text-sm font-medium text-slate-300 mb-1.5">Notes</label>
                      <textarea
                        value={reviewForm.notes}
                        onChange={(event) => setReviewForm((state) => ({ ...state, notes: event.target.value }))}
                        className="w-full min-h-[100px] rounded-lg border border-slate-700 bg-slate-800 px-4 py-2.5 text-sm text-slate-100 placeholder:text-slate-500 focus:outline-none focus:ring-2 focus:ring-blue-500/50 focus:border-blue-500"
                        placeholder="Add operator review notes"
                      />
                    </div>
                    <div>
                      <label className="block text-sm font-medium text-slate-300 mb-1.5">Metadata JSON</label>
                      <textarea
                        value={reviewForm.metadata_json}
                        onChange={(event) => setReviewForm((state) => ({ ...state, metadata_json: event.target.value }))}
                        className="w-full min-h-[96px] rounded-lg border border-slate-700 bg-slate-800 px-4 py-2.5 text-sm text-slate-100 font-mono placeholder:text-slate-500 focus:outline-none focus:ring-2 focus:ring-blue-500/50 focus:border-blue-500"
                        placeholder='{"zone_state":"inside"}'
                      />
                    </div>
                  </div>

                  <div className="flex flex-wrap gap-3">
                    <Button icon={Sparkles} loading={runningAnalysis} onClick={() => handleAnalyze(selectedItem.id)}>
                      Analyze
                    </Button>
                    <Button variant="secondary" icon={CheckCircle2} loading={savingReview} onClick={handleSaveReview}>
                      Save review
                    </Button>
                    <Button variant="outline" icon={RefreshCw} onClick={() => setRefreshIndex((value) => value + 1)}>
                      Reload record
                    </Button>
                    <Button variant="danger" icon={Trash2} onClick={handleDelete}>
                      Delete
                    </Button>
                  </div>
                </div>
              )}
            </CardContent>
          </Card>
        </div>
      )}
    </div>
  );
}
